from flask import Flask, request, jsonify, render_template, redirect, send_file, g
import json
import io
import qrcode
from dotenv import load_dotenv
from datetime import datetime, timedelta
from apscheduler.schedulers.background import BackgroundScheduler
import os
import re
import sqlite3

load_dotenv()

app = Flask(__name__)
# Render terminates HTTPS at its proxy; trust its headers so generated links use https://
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

app.secret_key = os.getenv('SECRET_KEY', 'dev-secret-key')

# ---------------------------------------------------------------------------
# Database
# Uses MySQL when MYSQL_HOST is set and reachable. Otherwise it falls back to a
# local SQLite database that is created and seeded with seats automatically,
# so the app always starts (e.g. after a free hosted database expires).
# ---------------------------------------------------------------------------
SQLITE_PATH = os.getenv('SQLITE_PATH', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'library.db'))
SEAT_NUMBERS = [f'{row}{n}' for row in 'ABC' for n in range(1, 9)]  # A1..C8


def _mysql_config():
    return dict(host=os.getenv('MYSQL_HOST'), user=os.getenv('MYSQL_USER'),
                password=os.getenv('MYSQL_PASSWORD') or '', database=os.getenv('MYSQL_DB'),
                port=int(os.getenv('MYSQL_PORT', 3306)), connect_timeout=5)


def _choose_backend():
    if not os.getenv('MYSQL_HOST'):
        return 'sqlite'
    try:
        import MySQLdb
        MySQLdb.connect(**_mysql_config()).close()
        return 'mysql'
    except Exception as e:  # unreachable / deleted database
        print(f'[db] MySQL unavailable ({e}); falling back to SQLite', flush=True)
        return 'sqlite'


DB_BACKEND = _choose_backend()
print(f'[db] using {DB_BACKEND}', flush=True)

sqlite3.register_adapter(datetime, lambda d: d.strftime('%Y-%m-%d %H:%M:%S'))
sqlite3.register_converter('DATETIME', lambda b: datetime.strptime(b.decode()[:19], '%Y-%m-%d %H:%M:%S'))


class _SQLiteCursor:
    """Lets the MySQL-style queries in this file run unchanged on SQLite."""

    def __init__(self, cur):
        self._cur = cur

    def execute(self, sql, params=()):
        sql = sql.replace('%s', '?').replace('NOW()', "datetime('now','localtime')")
        sql = re.sub(r'HOUR\(([^)]+)\)', r"CAST(strftime('%H', \1) AS INTEGER)", sql)
        return self._cur.execute(sql, params)

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def close(self):
        self._cur.close()


class _SQLiteConnection:
    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        return _SQLiteCursor(self._conn.cursor())

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


def get_db():
    if 'db' not in g:
        if DB_BACKEND == 'mysql':
            import MySQLdb
            g.db = MySQLdb.connect(**_mysql_config())
        else:
            g.db = _SQLiteConnection(sqlite3.connect(
                SQLITE_PATH, detect_types=sqlite3.PARSE_DECLTYPES, check_same_thread=False))
    return g.db


@app.teardown_appcontext
def _close_db(exc):
    db = g.pop('db', None)
    if db is not None:
        db.close()


def init_db():
    """Create tables and seats for the SQLite fallback (MySQL is assumed set up)."""
    if DB_BACKEND != 'sqlite':
        return
    with app.app_context():
        db = get_db()
        cur = db.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS seats (
                seat_number  VARCHAR(10) PRIMARY KEY,
                is_occupied  BOOLEAN DEFAULT FALSE,
                student_roll VARCHAR(50),
                allocated_at DATETIME,
                expires_at   DATETIME
            )""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS penalties (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                student_roll  VARCHAR(50) UNIQUE,
                report_count  INTEGER DEFAULT 0,
                is_blocked    BOOLEAN DEFAULT FALSE,
                blocked_until DATETIME,
                last_reported DATETIME
            )""")
        cur.execute("SELECT COUNT(*) FROM seats")
        if cur.fetchone()[0] == 0:
            for seat in SEAT_NUMBERS:
                cur.execute("INSERT INTO seats (seat_number, is_occupied) VALUES (%s, FALSE)", (seat,))
        db.commit()


init_db()

@app.route('/')
def home():
    cursor = get_db().cursor()
    cursor.execute("SELECT seat_number, is_occupied FROM seats")
    rows = cursor.fetchall()
    total = len(rows)
    free = sum(1 for r in rows if not r[1])
    occupied = sum(1 for r in rows if r[1])
    seats = [{'seat_number': row[0], 'is_occupied': bool(row[1])} for row in rows]
    return render_template('home.html', seats=seats, total=total, free=free, occupied=occupied)

@app.route('/allocate', methods=['POST'])
def allocate():
    data = request.get_json()
    seat_number = data.get('seat_number')
    student_roll = data.get('student_roll')

    cursor = get_db().cursor()

    cursor.execute("SELECT is_blocked, blocked_until FROM penalties WHERE student_roll = %s", (student_roll,))
    penalty = cursor.fetchone()
    if penalty and penalty[0] and penalty[1] > datetime.now():
        return jsonify({'success': False, 'message': 'You are blocked from booking seats for 24 hours due to ghost-seat reports!'})

    cursor.execute("SELECT * FROM seats WHERE seat_number = %s", (seat_number,))
    seat = cursor.fetchone()

    if seat[2] and seat[2] == student_roll:
        new_expires_at = datetime.now() + timedelta(hours=2)
        cursor.execute("UPDATE seats SET expires_at=%s WHERE seat_number=%s", (new_expires_at, seat_number))
        get_db().commit()
        return jsonify({'success': True, 'message': f'Seat {seat_number} extended for 2 more hours!'})

    if seat[2] and seat[2] != student_roll:
        return jsonify({'success': False, 'message': f'Seat {seat_number} is already occupied by someone else!'})

    allocated_at = datetime.now()
    expires_at = allocated_at + timedelta(hours=2)

    cursor.execute("""
        UPDATE seats 
        SET is_occupied=TRUE, student_roll=%s, allocated_at=%s, expires_at=%s 
        WHERE seat_number=%s
    """, (student_roll, allocated_at, expires_at, seat_number))
    get_db().commit()

    return jsonify({'success': True, 'message': f'Seat {seat_number} allocated to {student_roll} for 2 hours!'})

@app.route('/release', methods=['POST'])
def release():
    data = request.get_json()
    seat_number = data.get('seat_number')

    cursor = get_db().cursor()
    cursor.execute("""
        UPDATE seats 
        SET is_occupied=FALSE, student_roll=NULL, allocated_at=NULL, expires_at=NULL 
        WHERE seat_number=%s
    """, (seat_number,))
    get_db().commit()

    return jsonify({'success': True, 'message': f'Seat {seat_number} released!'})

@app.route('/seats', methods=['GET'])
def get_seats():
    cursor = get_db().cursor()
    cursor.execute("SELECT seat_number, is_occupied, student_roll, expires_at FROM seats")
    rows = cursor.fetchall()

    seats = []
    for row in rows:
        seats.append({
            'seat_number': row[0],
            'is_occupied': bool(row[1]),
            'student_roll': row[2],
            'expires_at': str(row[3]) if row[3] else None
        })

    return jsonify(seats)

@app.route('/report', methods=['POST'])
def report():
    data = request.get_json()
    seat_number = data.get('seat_number')

    cursor = get_db().cursor()
    cursor.execute("SELECT student_roll FROM seats WHERE seat_number = %s", (seat_number,))
    seat = cursor.fetchone()

    if not seat or not seat[0]:
        return jsonify({'success': False, 'message': 'Seat is not occupied!'})

    student_roll = seat[0]

    cursor.execute("SELECT * FROM penalties WHERE student_roll = %s", (student_roll,))
    penalty = cursor.fetchone()

    if not penalty:
        cursor.execute("""
            INSERT INTO penalties (student_roll, report_count, is_blocked, last_reported) 
            VALUES (%s, 1, FALSE, NOW())
        """, (student_roll,))
    else:
        new_count = penalty[2] + 1
        is_blocked = new_count >= 2
        blocked_until = datetime.now() + timedelta(hours=24) if is_blocked else None
        cursor.execute("""
            UPDATE penalties 
            SET report_count=%s, is_blocked=%s, blocked_until=%s, last_reported=NOW()
            WHERE student_roll=%s
        """, (new_count, is_blocked, blocked_until, student_roll))

    get_db().commit()

    if penalty and penalty[2] + 1 >= 2:
        return jsonify({'success': True, 'message': f'{student_roll} has been blocked for 24 hours!'})
    return jsonify({'success': True, 'message': f'Warning issued to {student_roll}!'})

@app.route('/penalties', methods=['GET'])
def get_penalties():
    cursor = get_db().cursor()
    cursor.execute("SELECT student_roll, report_count, is_blocked, blocked_until FROM penalties")
    rows = cursor.fetchall()

    penalties = []
    for row in rows:
        penalties.append({
            'student_roll': row[0],
            'report_count': row[1],
            'is_blocked': bool(row[2]),
            'blocked_until': str(row[3]) if row[3] else None
        })

    return jsonify(penalties)

@app.route('/analytics', methods=['GET'])
def analytics():
    cursor = get_db().cursor()

    cursor.execute("SELECT COUNT(*) FROM seats WHERE is_occupied = TRUE")
    occupied = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM seats WHERE is_occupied = FALSE")
    free = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM seats")
    total = cursor.fetchone()[0]

    cursor.execute("""
        SELECT HOUR(allocated_at), COUNT(*) 
        FROM seats 
        WHERE allocated_at IS NOT NULL 
        GROUP BY HOUR(allocated_at) 
        ORDER BY HOUR(allocated_at)
    """)
    hourly = cursor.fetchall()
    hourly_data = {str(row[0]): row[1] for row in hourly}
    utilization = round((occupied / total) * 100, 1) if total > 0 else 0

    return jsonify({
        'total': total,
        'occupied': occupied,
        'free': free,
        'utilization_percent': utilization,
        'hourly_data': hourly_data
    })

@app.route('/qr/<seat_number>')
def generate_qr(seat_number):
    url = f"{request.url_root.rstrip('/')}/scan/{seat_number}"  # works on any domain
    qr = qrcode.QRCode(version=1, box_size=10, border=5)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color='black', back_color='white')
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return send_file(buf, mimetype='image/png')

@app.route('/admin')
def admin():
    cursor = get_db().cursor()

    cursor.execute("SELECT seat_number, is_occupied, student_roll, allocated_at, expires_at FROM seats")
    rows = cursor.fetchall()

    seats = []
    for row in rows:
        now = datetime.now()
        expires = row[4]
        if not row[1]:
            status = 'free'
        elif expires and (expires - now).total_seconds() < 900:
            status = 'expiring'
        else:
            status = 'occupied'
        seats.append({
            'seat_number': row[0],
            'is_occupied': bool(row[1]),
            'student_roll': row[2] or '',
            'expires_at': str(row[4]) if row[4] else None,
            'status': status
        })

    cursor.execute("SELECT student_roll, report_count, is_blocked, blocked_until FROM penalties")
    pen_rows = cursor.fetchall()
    penalties = [{'student_roll': r[0], 'report_count': r[1], 'is_blocked': bool(r[2]), 'blocked_until': str(r[3]) if r[3] else None} for r in pen_rows]

    total = len(seats)
    available = sum(1 for s in seats if s['status'] == 'free')
    occupied = sum(1 for s in seats if s['status'] != 'free')
    expiring = sum(1 for s in seats if s['status'] == 'expiring')
    blocked_count = sum(1 for p in penalties if p['is_blocked'])
    occ_pct = round((occupied / total) * 100) if total > 0 else 0
    avail_pct = round((available / total) * 100) if total > 0 else 0

    return render_template('admin.html',
        seats=seats,
        seats_json=json.dumps(seats),
        penalties=penalties,
        activity=[],
        total_seats=total,
        available=available,
        occupied=occupied,
        expiring=expiring,
        blocked_count=blocked_count,
        occ_pct=occ_pct,
        avail_pct=avail_pct
    )

@app.route('/scan/<seat_number>')
def scan(seat_number):
    cursor = get_db().cursor()
    cursor.execute("SELECT is_occupied, student_roll, expires_at FROM seats WHERE seat_number = %s", (seat_number,))
    seat = cursor.fetchone()

    if not seat:
        return "Seat not found", 404

    is_occupied = bool(seat[0])
    expires_at = str(seat[2]) if seat[2] else None

    return render_template('scan.html',
        seat_number=seat_number,
        is_occupied=is_occupied,
        expires_at=expires_at,
        is_blocked=False,
        blocked_until=None
    )

@app.route('/analytics-page')
def analytics_page():
    cursor = get_db().cursor()

    cursor.execute("SELECT COUNT(*) FROM seats WHERE is_occupied = TRUE")
    occupied = cursor.fetchone()[0]

    cursor.execute("SELECT COUNT(*) FROM seats")
    total = cursor.fetchone()[0]

    cursor.execute("""
        SELECT HOUR(allocated_at), COUNT(*) 
        FROM seats 
        WHERE allocated_at IS NOT NULL 
        GROUP BY HOUR(allocated_at) 
        ORDER BY HOUR(allocated_at)
    """)
    hourly_rows = cursor.fetchall()

    all_hours = {str(h): 0 for h in range(8, 21)}
    for row in hourly_rows:
        all_hours[str(row[0])] = row[1]

    max_val = max(all_hours.values()) if all_hours else 1
    hourly_labels = list(all_hours.keys())
    hourly_data = [round((v / max_val) * 100) if max_val > 0 else 0 for v in all_hours.values()]

    cursor.execute("SELECT seat_number, COUNT(*) as bookings FROM seats GROUP BY seat_number")
    hmap_rows = cursor.fetchall()
    max_bookings = max([r[1] for r in hmap_rows], default=1)
    heatmap_data = [{'seat': r[0], 'pct': round((r[1] / max_bookings) * 100)} for r in hmap_rows]

    day_stats = [
        {'name': 'Mon', 'pct': 68},
        {'name': 'Tue', 'pct': 74},
        {'name': 'Wed', 'pct': 82},
        {'name': 'Thu', 'pct': 88},
        {'name': 'Fri', 'pct': 70},
        {'name': 'Sat', 'pct': 45},
    ]

    occ_pct = round((occupied / total) * 100) if total > 0 else 0

    return render_template('analytics.html',
        total_sessions=occupied,
        peak_pct=occ_pct,
        peak_hour='12pm',
        expired_count=0,
        avg_session=90,
        hourly_labels=json.dumps(hourly_labels),
        hourly_data=json.dumps(hourly_data),
        heatmap_data=json.dumps(heatmap_data),
        day_stats=day_stats,
        logs=[]
    )

@app.route('/free', methods=['POST'])
def free_seat():
    seat_number = request.form.get('seat_number')
    cursor = get_db().cursor()
    cursor.execute("""
        UPDATE seats 
        SET is_occupied=FALSE, student_roll=NULL, allocated_at=NULL, expires_at=NULL 
        WHERE seat_number=%s
    """, (seat_number,))
    get_db().commit()
    return redirect('/admin')

def auto_expire_seats():
    with app.app_context():
        cursor = get_db().cursor()
        cursor.execute("""
            UPDATE seats 
            SET is_occupied=FALSE, student_roll=NULL, allocated_at=NULL, expires_at=NULL 
            WHERE is_occupied=TRUE AND expires_at < NOW()
        """)
        get_db().commit()
        cursor.close()

scheduler = BackgroundScheduler()
scheduler.add_job(func=auto_expire_seats, trigger='interval', minutes=1)
scheduler.start()

if __name__ == '__main__':
    app.run(debug=True)