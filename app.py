import os, sys, json, sqlite3, threading, webbrowser
import urllib.request, urllib.parse, urllib.error
import concurrent.futures
from flask import (Flask, render_template, request, redirect,
                   url_for, flash, Response, abort, jsonify)

# ── Paths ─────────────────────────────────────────────────────────────────────
if getattr(sys, 'frozen', False):
    BASE_DIR = sys._MEIPASS
    DATA_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    DATA_DIR = BASE_DIR

DB_PATH = os.path.join(DATA_DIR, 'comics.db')
app = Flask(__name__,
            template_folder=os.path.join(BASE_DIR, 'templates'),
            static_folder=os.path.join(BASE_DIR, 'static'))
app.secret_key = 'comic_vault_secret_2025'

# ── Database ──────────────────────────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    conn.execute('''CREATE TABLE IF NOT EXISTS comics (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL, series TEXT DEFAULT '', number TEXT DEFAULT '',
        publisher TEXT DEFAULT '', author TEXT DEFAULT '',
        price REAL DEFAULT 0, status TEXT DEFAULT 'unread',
        cover BLOB, rating INTEGER DEFAULT 0, notes TEXT DEFAULT '',
        collection_id INTEGER DEFAULT NULL,
        created_at TEXT DEFAULT (strftime('%Y-%m-%d','now'))
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS collections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL, publisher TEXT DEFAULT '',
        total_issues INTEGER DEFAULT 0, coll_status TEXT DEFAULT 'collecting',
        cover BLOB, notes TEXT DEFAULT '',
        created_at TEXT DEFAULT (strftime('%Y-%m-%d','now'))
    )''')
    conn.execute('''CREATE TABLE IF NOT EXISTS publishers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE, type TEXT DEFAULT 'publisher',
        country TEXT DEFAULT '', notes TEXT DEFAULT '',
        created_at TEXT DEFAULT (strftime('%Y-%m-%d','now'))
    )''')
    # Creators table (writers & artists)
    conn.execute('''CREATE TABLE IF NOT EXISTS creators (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        role TEXT DEFAULT 'both',
        notes TEXT DEFAULT '',
        created_at TEXT DEFAULT (strftime('%Y-%m-%d','now'))
    )''')
    # Migrate: add new columns to comics if missing
    for col, default in [('collection_id','NULL'), ('category',"'comic'"),
                         ('writer',"''"), ('artist',"''")]:
        try:
            conn.execute(f'ALTER TABLE comics ADD COLUMN {col} TEXT DEFAULT {default}')
        except Exception:
            pass

    # Bulk pricing support
    for col, default in [('purchase_price','0'), ('current_price','0')]:
        try:
            conn.execute(f'ALTER TABLE comics ADD COLUMN {col} REAL DEFAULT {default}')
        except Exception:
            pass

    conn.execute('''CREATE TABLE IF NOT EXISTS price_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        comic_id INTEGER,
        old_price REAL,
        new_price REAL,
        changed_at TEXT DEFAULT (strftime('%Y-%m-%d','now'))
    )''')

    # Seed publishers
    existing = conn.execute('SELECT COUNT(*) FROM publishers').fetchone()[0]
    if existing == 0:
        defaults = [
            ('Ovni Press','publisher','Argentina'), ('Ivrea','publisher','Argentina'),
            ('UTOPIA','publisher','Argentina'), ('DC Comics','publisher','USA'),
            ('Marvel Comics','publisher','USA'), ('Image Comics','publisher','USA'),
            ('Dark Horse','publisher','USA'), ('Panini Comics','publisher','España'),
            ('ECC Ediciones','publisher','España'), ('Planeta Comic','publisher','España'),
            ('Editorial Kamite','publisher','México'), ('Toukan Mexico','publisher','México'),
            ('Viz Media','publisher','USA'), ('Shueisha','publisher','Japón'),
            ('Shogakukan','publisher','Japón'), ('Kadokawa','publisher','Japón'),
            ('Penguin Random House','distributor','Argentina'),
            ('Musimundo','distributor','Argentina'),
            ('La Nación','distributor','Argentina'),
        ]
        conn.executemany('INSERT OR IGNORE INTO publishers (name,type,country) VALUES (?,?,?)', defaults)
    conn.commit(); conn.close()

def get_config(key, default=''):
    conn = get_db()
    row  = conn.execute('SELECT value FROM config WHERE key=?', (key,)).fetchone()
    conn.close()
    return row['value'] if row else default

def set_config(key, value):
    conn = get_db()
    conn.execute('INSERT OR REPLACE INTO config (key,value) VALUES (?,?)', (key, value))
    conn.commit(); conn.close()

# ── Image / API helpers ───────────────────────────────────────────────────────
CV_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
    'Accept': 'application/json, image/*, */*',
    'Accept-Language': 'es-AR,es;q=0.9,en;q=0.8',
    'Referer': 'https://comicvine.gamespot.com/',
}

def fetch_image(url):
    if not url: return None
    try:
        req = urllib.request.Request(url, headers=CV_HEADERS)
        with urllib.request.urlopen(req, timeout=20) as r: return r.read()
    except Exception: return None

CV_BASE = 'https://comicvine.gamespot.com/api'

def cv_get(endpoint, params):
    api_key = get_config('cv_api_key')
    if not api_key: return None
    params.update({'api_key': api_key, 'format': 'json'})
    url = f'{CV_BASE}/{endpoint}/?{urllib.parse.urlencode(params)}'
    try:
        req = urllib.request.Request(url, headers=CV_HEADERS)
        with urllib.request.urlopen(req, timeout=20) as r: return json.loads(r.read())
    except Exception: return None

def fmt_issue(item):
    vol = item.get('volume') or {}
    img = item.get('image') or {}
    name   = (item.get('name') or '').strip()
    series = (vol.get('name') or '').strip()
    return {
        'cv_id':    item.get('id'), 'title': name if name else series,
        'series':   series, 'number': str(item.get('issue_number') or '').strip(),
        'publisher':'', 'author':'',
        'cover_url': img.get('medium_url',''), 'cover_hd': img.get('original_url',''),
        'date': item.get('cover_date') or item.get('store_date') or '',
        'desc': (item.get('deck') or ''),
    }

def search_cover_images(query, series="", number=""):
    results = []; lock = __import__('threading').Lock()
    def add(items):
        with lock: results.extend(items)

    def _google_books():
        out = []
        # Build a specific query: prefer "Series Volume N" format when we have a number
        if series and number:
            gq = f'{series} {number}'
        elif series:
            gq = series
        else:
            gq = query
        try:
            url = f'https://www.googleapis.com/books/v1/volumes?q={urllib.parse.quote(gq)}&maxResults=12'
            with urllib.request.urlopen(urllib.request.Request(url, headers=CV_HEADERS), timeout=10) as r:
                data = json.loads(r.read())
            for item in data.get('items', []):
                info = item.get('volumeInfo', {})
                imgs = info.get('imageLinks', {})
                thumb = imgs.get('thumbnail') or imgs.get('smallThumbnail')
                if thumb:
                    thumb = thumb.replace('http://', 'https://').replace('&edge=curl','')
                    out.append({'thumb': thumb, 'full': thumb.replace('zoom=1','zoom=3'),
                                'title': info.get('title',''), 'source': 'Google Books'})
        except Exception: pass
        return out

    def _open_library():
        out = []
        if series and number:
            olq = f'{series} {number}'
        elif series:
            olq = series
        else:
            olq = query
        try:
            url = f'https://openlibrary.org/search.json?q={urllib.parse.quote(olq)}&limit=10&fields=key,title,cover_i'
            with urllib.request.urlopen(urllib.request.Request(url, headers=CV_HEADERS), timeout=10) as r:
                data = json.loads(r.read())
            for doc in data.get('docs', []):
                cid = doc.get('cover_i')
                if cid:
                    out.append({'thumb': f'https://covers.openlibrary.org/b/id/{cid}-M.jpg',
                                'full':  f'https://covers.openlibrary.org/b/id/{cid}-L.jpg',
                                'title': doc.get('title',''), 'source': 'Open Library'})
        except Exception: pass
        return out

    def _mangadex():
        """Search MangaDex. If number is given, fetch ALL volume covers for the manga
        and try to return the one matching that volume number first."""
        out = []
        search_title = series if series else query
        for lang_filter in ['&availableTranslatedLanguage[]=es&availableTranslatedLanguage[]=es-la', '']:
            try:
                url = (f'https://api.mangadex.org/manga?title={urllib.parse.quote(search_title)}&limit=10'
                       f'&includes[]=cover_art&order[relevance]=desc{lang_filter}')
                hdrs = {**CV_HEADERS, 'Referer': 'https://mangadex.org/'}
                with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=10) as r:
                    data = json.loads(r.read())
                for m in data.get('data', []):
                    mid = m['id']
                    t   = m.get('attributes',{}).get('title',{})
                    title = t.get('es') or t.get('es-la') or t.get('en') or t.get('ja-ro') or search_title

                    if number:
                        # Fetch all covers for this manga and find the matching volume
                        try:
                            covers_url = (f'https://api.mangadex.org/cover'
                                          f'?manga[]={mid}&limit=100&order[volume]=asc')
                            with urllib.request.urlopen(
                                urllib.request.Request(covers_url, headers=hdrs), timeout=10
                            ) as rc:
                                cdata = json.loads(rc.read())
                            covers = cdata.get('data', [])
                            # Try to find exact volume match first
                            matched = [c for c in covers
                                       if str((c.get('attributes') or {}).get('volume','') or '').strip() == number.strip()]
                            # Fall back to all covers if no match (let user choose)
                            show = matched if matched else covers
                            for c in show:
                                fname = (c.get('attributes') or {}).get('fileName','')
                                vol   = (c.get('attributes') or {}).get('volume','')
                                if fname:
                                    base = f'https://uploads.mangadex.org/covers/{mid}/{fname}'
                                    lbl  = f'{title} Vol.{vol}' if vol else title
                                    out.append({'thumb': base+'.256.jpg', 'full': base+'.512.jpg',
                                                'title': lbl, 'source': 'MangaDex'})
                        except Exception:
                            # Fallback: just use the main cover
                            crel = next((r for r in m.get('relationships',[]) if r['type']=='cover_art'), None)
                            if crel:
                                fname = (crel.get('attributes') or {}).get('fileName','')
                                if fname:
                                    base = f'https://uploads.mangadex.org/covers/{mid}/{fname}'
                                    out.append({'thumb': base+'.256.jpg', 'full': base+'.512.jpg',
                                                'title': title, 'source': 'MangaDex'})
                    else:
                        # No number: just return the main/first cover
                        crel = next((r for r in m.get('relationships',[]) if r['type']=='cover_art'), None)
                        if crel:
                            fname = (crel.get('attributes') or {}).get('fileName','')
                            if fname:
                                base = f'https://uploads.mangadex.org/covers/{mid}/{fname}'
                                out.append({'thumb': base+'.256.jpg', 'full': base+'.512.jpg',
                                            'title': title, 'source': 'MangaDex'})
                if out: break
            except Exception: pass
        return out

    def _comicvine():
        out = []
        if not get_config('cv_api_key'): return out
        search_q = series if series else query
        try:
            if number:
                # Search issues directly — more specific results
                data = cv_get('search', {'query': f'{search_q} {number}', 'resources': 'issue',
                                         'field_list': 'id,name,issue_number,volume,image', 'limit': 12})
                if data and data.get('status_code') == 1:
                    for item in data.get('results', []):
                        img = (item.get('image') or {})
                        thumb = img.get('medium_url','')
                        if thumb:
                            vol_name = (item.get('volume') or {}).get('name','')
                            inum     = item.get('issue_number','')
                            lbl      = f'{vol_name} #{inum}' if vol_name else (item.get('name','') or search_q)
                            out.append({'thumb': thumb, 'full': img.get('original_url','') or thumb,
                                        'title': lbl, 'source': 'ComicVine'})
            if not out:
                # Fallback to volume search
                data = cv_get('search', {'query': search_q, 'resources': 'volume',
                                         'field_list': 'id,name,image,publisher', 'limit': 8})
                if data and data.get('status_code') == 1:
                    for item in data.get('results', []):
                        img = (item.get('image') or {})
                        thumb = img.get('medium_url','')
                        if thumb:
                            pub = (item.get('publisher') or {}).get('name','')
                            out.append({'thumb': thumb, 'full': img.get('original_url','') or thumb,
                                        'title': f"{item.get('name','')} ({pub})" if pub else item.get('name',''),
                                        'source': 'ComicVine'})
        except Exception: pass
        return out

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for f in concurrent.futures.as_completed(
            {pool.submit(fn): fn for fn in [_google_books, _open_library, _mangadex, _comicvine]},
            timeout=12
        ):
            try: add(f.result())
            except Exception: pass

    seen, unique = set(), []
    for r in results:
        u = r.get('full') or r.get('thumb')
        if u and u not in seen:
            seen.add(u); unique.append(r)
    return unique[:24]

# ══════════════════════════════════════════════════════════════════════════════
# ROUTES
# ══════════════════════════════════════════════════════════════════════════════

@app.route('/')
def index():
    PER_PAGE  = 24
    conn      = get_db()
    search    = request.args.get('search','').strip()
    status    = request.args.get('status','')
    series    = request.args.get('series','')
    publisher = request.args.get('publisher','')
    category  = request.args.get('category','')
    sort      = request.args.get('sort','series')
    page      = max(1, int(request.args.get('page', 1) or 1))

    where = 'WHERE 1=1'; p = []
    if search:
        where += ' AND (title LIKE ? OR series LIKE ? OR author LIKE ? OR publisher LIKE ? OR writer LIKE ? OR artist LIKE ?)'
        p += [f'%{search}%']*6
    if status:    where += ' AND status=?';                       p.append(status)
    if series:    where += ' AND series=?';                       p.append(series)
    if publisher:
        if publisher == '__missing':
            where += " AND (publisher IS NULL OR TRIM(publisher)='')"
        else:
            where += ' AND publisher=?'
            p.append(publisher)
    if category:  where += " AND COALESCE(category,'comic')=?";  p.append(category)

    sort_map = {'series':'series, CAST(number AS INTEGER), title', 'title':'title',
                'price':'price DESC', 'rating':'rating DESC', 'newest':'created_at DESC'}
    order = sort_map.get(sort, 'series, CAST(number AS INTEGER), title')

    total  = conn.execute(f'SELECT COUNT(*) FROM comics {where}', p).fetchone()[0]
    pages  = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page   = min(page, pages)
    offset = (page - 1) * PER_PAGE

    mode = request.args.get('mode','')

    # ── "A leer" mode: next unread per series ────────────────────────────────
    if mode == 'next_read':
        next_sql = (
            "SELECT c.* FROM comics c "
            "INNER JOIN ("
            "  SELECT series, MIN(CAST(number AS INTEGER)) AS min_unread "
            "  FROM comics WHERE status='unread' AND TRIM(series)!='' GROUP BY series"
            ") s ON c.series=s.series "
            "   AND CAST(c.number AS INTEGER)=s.min_unread AND c.status='unread' "
            "ORDER BY (SELECT COUNT(*) FROM comics c2 WHERE c2.series=c.series AND c2.status='read') DESC, c.series"
        )
        next_reads = conn.execute(next_sql).fetchall()
        standalone = conn.execute(
            "SELECT * FROM comics WHERE status='unread' AND (TRIM(series)='' OR series IS NULL) ORDER BY created_at DESC LIMIT 20"
        ).fetchall()
        all_comics = list(next_reads) + list(standalone)
        series_list      = conn.execute("SELECT DISTINCT series FROM comics WHERE series!='' ORDER BY series").fetchall()
        pub_list         = conn.execute("SELECT DISTINCT publisher FROM comics WHERE publisher!='' ORDER BY publisher").fetchall()
        collections_list = conn.execute('SELECT id, name FROM collections ORDER BY name').fetchall()
        publishers_list  = [r['name'] for r in conn.execute('SELECT name FROM publishers ORDER BY name').fetchall()]
        conn.close()
        return render_template('index.html', comics=all_comics, series_list=series_list,
                               pub_list=pub_list, search='', status='', selected_series='',
                               selected_publisher='', selected_category='', sort='series',
                               collections_list=collections_list, publishers_list=publishers_list,
                               page=1, pages=1, total=len(all_comics), per_page=999,
                               series_with_gaps=set(), mode='next_read')

    comics      = conn.execute(f'SELECT * FROM comics {where} ORDER BY {order} LIMIT ? OFFSET ?',
                               p + [PER_PAGE, offset]).fetchall()

    # Gap detection
    series_with_gaps = set()
    if not search:
        gap_rows = conn.execute(
            "SELECT series, GROUP_CONCAT(CAST(number AS INTEGER) ORDER BY CAST(number AS INTEGER)) AS nums "
            "FROM comics WHERE series!='' AND number!='' AND CAST(number AS INTEGER)>0 "
            "GROUP BY series HAVING COUNT(*)>1"
        ).fetchall()
        for row in gap_rows:
            try:
                nums = [int(x) for x in (row['nums'] or '').split(',') if x.strip().isdigit()]
                if nums and len(nums) < (max(nums) - min(nums) + 1):
                    series_with_gaps.add(row['series'])
            except Exception:
                pass

    series_list      = conn.execute("SELECT DISTINCT series FROM comics WHERE series!='' ORDER BY series").fetchall()
    pub_list         = conn.execute("SELECT DISTINCT publisher FROM comics WHERE publisher!='' ORDER BY publisher").fetchall()
    collections_list = conn.execute('SELECT id, name FROM collections ORDER BY name').fetchall()
    publishers_list  = [r['name'] for r in conn.execute('SELECT name FROM publishers ORDER BY name').fetchall()]
    conn.close()
    return render_template('index.html', comics=comics, series_list=series_list,
                           pub_list=pub_list,
                           search=search, status=status, selected_series=series,
                           selected_publisher=publisher, selected_category=category,
                           sort=sort, collections_list=collections_list,
                           publishers_list=publishers_list,
                           page=page, pages=pages, total=total, per_page=PER_PAGE,
                           series_with_gaps=series_with_gaps, mode=mode)


@app.route('/cover/<int:comic_id>')
def get_cover(comic_id):
    conn  = get_db()
    comic = conn.execute('SELECT cover FROM comics WHERE id=?', (comic_id,)).fetchone()
    conn.close()
    if comic and comic['cover']: return Response(comic['cover'], mimetype='image/jpeg')
    abort(404)


@app.route('/collection-cover/<int:coll_id>')
def get_collection_cover(coll_id):
    conn = get_db()
    row  = conn.execute('SELECT cover FROM collections WHERE id=?', (coll_id,)).fetchone()
    conn.close()
    if row and row['cover']: return Response(row['cover'], mimetype='image/jpeg')
    abort(404)


# ── Add / Edit comic ──────────────────────────────────────────────────────────
def _handle_comic_post(req, existing_id=None):
    """Shared POST handler for add and edit."""
    conn = get_db()

    # Cover
    cover_data = None
    f = req.files.get('cover')
    if f and f.filename:
        cover_data = f.read()
    else:
        cu = req.form.get('cover_url_selected','').strip()
        if cu: cover_data = fetch_image(cu)

    # Inline collection creation
    new_coll = req.form.get('new_collection_name','').strip()
    if new_coll:
        try:
            conn.execute('INSERT INTO collections (name, publisher) VALUES (?,?)',
                         (new_coll, req.form.get('publisher','').strip()))
            conn.commit()
            coll_id = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
        except Exception:
            coll_id = req.form.get('collection_id') or None
    else:
        coll_id = req.form.get('collection_id') or None

    # Auto-register writer/artist in creators table
    for name, role in [(req.form.get('writer','').strip(), 'writer'),
                       (req.form.get('artist','').strip(), 'artist')]:
        if name:
            try:
                conn.execute('INSERT OR IGNORE INTO creators (name, role) VALUES (?,?)', (name, role))
            except Exception: pass

    vals = (
        req.form['title'].strip(),
        req.form.get('series','').strip(),
        req.form.get('number','').strip(),
        req.form.get('publisher','').strip(),
        req.form.get('author','').strip(),
        float(req.form.get('price',0) or 0),
        req.form.get('status','unread'),
        int(req.form.get('rating',0) or 0),
        req.form.get('notes','').strip(),
        coll_id,
        req.form.get('category','comic'),
        req.form.get('writer','').strip(),
        req.form.get('artist','').strip(),
    )

    if existing_id:
        if cover_data:
            conn.execute('''UPDATE comics SET title=?,series=?,number=?,publisher=?,author=?,
                price=?,status=?,rating=?,notes=?,collection_id=?,category=?,writer=?,artist=?,cover=?
                WHERE id=?''', vals + (cover_data, existing_id))
        else:
            conn.execute('''UPDATE comics SET title=?,series=?,number=?,publisher=?,author=?,
                price=?,status=?,rating=?,notes=?,collection_id=?,category=?,writer=?,artist=?
                WHERE id=?''', vals + (existing_id,))
    else:
        conn.execute('''INSERT INTO comics
            (title,series,number,publisher,author,price,status,rating,notes,collection_id,category,writer,artist,cover)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', vals + (cover_data,))

    conn.commit(); conn.close()
    return coll_id


@app.route('/add', methods=['GET','POST'])
def add_comic():
    if request.method == 'POST':
        _handle_comic_post(request)
        flash('¡Cómic agregado a la colección!', 'success')
        return redirect(url_for('index'))
    conn = get_db()
    collections = conn.execute('SELECT id,name FROM collections ORDER BY name').fetchall()
    conn.close()
    return render_template('add_edit.html', comic=None, action='add', collections=collections)


@app.route('/edit/<int:comic_id>', methods=['GET','POST'])
def edit_comic(comic_id):
    conn  = get_db()
    comic = conn.execute('SELECT * FROM comics WHERE id=?', (comic_id,)).fetchone()
    if not comic: conn.close(); abort(404)
    if request.method == 'POST':
        conn.close()
        _handle_comic_post(request, existing_id=comic_id)
        flash('¡Cómic actualizado!', 'success')
        return redirect(url_for('index'))
    collections = conn.execute('SELECT id,name FROM collections ORDER BY name').fetchall()
    conn.close()
    return render_template('add_edit.html', comic=comic, action='edit', collections=collections)


@app.route('/delete/<int:comic_id>', methods=['POST'])
def delete_comic(comic_id):
    conn = get_db()
    conn.execute('DELETE FROM comics WHERE id=?', (comic_id,))
    conn.commit(); conn.close()
    flash('Cómic eliminado.', 'warning')
    return redirect(url_for('index'))


# ── Collections ───────────────────────────────────────────────────────────────
@app.route('/collections')
def collections():
    PER_PAGE = 12
    page  = max(1, int(request.args.get('page', 1) or 1))
    conn  = get_db()
    total_c = conn.execute('SELECT COUNT(*) FROM collections').fetchone()[0]
    pages = max(1, (total_c + PER_PAGE - 1) // PER_PAGE)
    page  = min(page, pages)
    colls = conn.execute('SELECT * FROM collections ORDER BY name LIMIT ? OFFSET ?',
                         (PER_PAGE, (page-1)*PER_PAGE)).fetchall()
    result = []
    for c in colls:
        owned   = conn.execute('SELECT COUNT(*) FROM comics WHERE collection_id=?', (c['id'],)).fetchone()[0]
        read    = conn.execute("SELECT COUNT(*) FROM comics WHERE collection_id=? AND status='read'", (c['id'],)).fetchone()[0]
        total   = c['total_issues'] or 0
        missing = max(0, total - owned) if total else None
        result.append({'id': c['id'], 'name': c['name'], 'publisher': c['publisher'],
                       'total_issues': total, 'coll_status': c['coll_status'],
                       'owned': owned, 'read': read, 'missing': missing, 'has_cover': bool(c['cover'])})
    conn.close()
    return render_template('collections.html', collections=result,
                           page=page, pages=pages, total=total_c)


@app.route('/collections/add', methods=['GET','POST'])
def add_collection():
    if request.method == 'POST':
        cover_data = None
        f = request.files.get('cover')
        if f and f.filename: cover_data = f.read()
        else:
            cu = request.form.get('cover_url_selected','').strip()
            if cu: cover_data = fetch_image(cu)
        conn = get_db()
        conn.execute('INSERT INTO collections (name,publisher,total_issues,coll_status,cover,notes) VALUES (?,?,?,?,?,?)',
                     (request.form['name'].strip(), request.form.get('publisher','').strip(),
                      int(request.form.get('total_issues',0) or 0),
                      request.form.get('coll_status','collecting'), cover_data,
                      request.form.get('notes','').strip()))
        conn.commit(); conn.close()
        flash('¡Serie creada!', 'success')
        return redirect(url_for('collections'))
    return render_template('collection_form.html', collection=None, action='add')


@app.route('/collections/edit/<int:coll_id>', methods=['GET','POST'])
def edit_collection(coll_id):
    conn = get_db()
    coll = conn.execute('SELECT * FROM collections WHERE id=?', (coll_id,)).fetchone()
    if not coll: conn.close(); abort(404)
    if request.method == 'POST':
        cover_data = None
        f = request.files.get('cover')
        if f and f.filename: cover_data = f.read()
        else:
            cu = request.form.get('cover_url_selected','').strip()
            if cu: cover_data = fetch_image(cu)
        if cover_data:
            conn.execute('UPDATE collections SET name=?,publisher=?,total_issues=?,coll_status=?,cover=?,notes=? WHERE id=?',
                         (request.form['name'].strip(), request.form.get('publisher','').strip(),
                          int(request.form.get('total_issues',0) or 0),
                          request.form.get('coll_status','collecting'), cover_data,
                          request.form.get('notes','').strip(), coll_id))
        else:
            conn.execute('UPDATE collections SET name=?,publisher=?,total_issues=?,coll_status=?,notes=? WHERE id=?',
                         (request.form['name'].strip(), request.form.get('publisher','').strip(),
                          int(request.form.get('total_issues',0) or 0),
                          request.form.get('coll_status','collecting'),
                          request.form.get('notes','').strip(), coll_id))
        conn.commit(); conn.close()
        flash('¡Serie actualizada!', 'success')
        return redirect(url_for('collections'))
    conn.close()
    return render_template('collection_form.html', collection=coll, action='edit')


@app.route('/collections/delete/<int:coll_id>', methods=['POST'])
def delete_collection(coll_id):
    conn = get_db()
    conn.execute('UPDATE comics SET collection_id=NULL WHERE collection_id=?', (coll_id,))
    conn.execute('DELETE FROM collections WHERE id=?', (coll_id,))
    conn.commit(); conn.close()
    flash('Serie eliminada.', 'warning')
    return redirect(url_for('collections'))


@app.route('/collections/<int:coll_id>')
def collection_detail(coll_id):
    conn   = get_db()
    coll   = conn.execute('SELECT * FROM collections WHERE id=?', (coll_id,)).fetchone()
    if not coll: conn.close(); abort(404)
    comics = conn.execute('SELECT * FROM comics WHERE collection_id=? ORDER BY CAST(number AS INTEGER), title', (coll_id,)).fetchall()
    owned  = len(comics)
    read   = sum(1 for c in comics if c['status']=='read')
    total  = coll['total_issues'] or 0
    conn.close()
    return render_template('collection_detail.html', coll=coll, comics=comics,
                           owned=owned, read=read, total=total,
                           missing=max(0,total-owned) if total else None)


# ── Stats ─────────────────────────────────────────────────────────────────────
@app.route('/stats')
def stats():
    conn = get_db()
    total_spent  = conn.execute('SELECT COALESCE(SUM(price),0) FROM comics').fetchone()[0]
    total_comics = conn.execute('SELECT COUNT(*) FROM comics').fetchone()[0]
    read_count   = conn.execute("SELECT COUNT(*) FROM comics WHERE status='read'").fetchone()[0]
    unread_count = conn.execute("SELECT COUNT(*) FROM comics WHERE status='unread'").fetchone()[0]
    avg_rating   = conn.execute('SELECT COALESCE(AVG(NULLIF(rating,0)),0) FROM comics').fetchone()[0]

    # Category breakdown (comic vs manga)
    cat_data = conn.execute('''
        SELECT COALESCE(NULLIF(category,''),'comic') AS cat, COUNT(*) AS qty,
               COALESCE(SUM(price),0) AS spent
        FROM comics GROUP BY cat
    ''').fetchall()
    category_counts = {r['cat']: {'qty': r['qty'], 'spent': r['spent']} for r in cat_data}
    comic_count = category_counts.get('comic', {}).get('qty', 0)
    manga_count = category_counts.get('manga', {}).get('qty', 0)
    comic_spent = category_counts.get('comic', {}).get('spent', 0)
    manga_spent = category_counts.get('manga', {}).get('spent', 0)

    # Series stats with total spent
    by_series = conn.execute('''
        SELECT COALESCE(NULLIF(series,''), title) AS name,
               SUM(price) AS total, COUNT(*) AS qty
        FROM comics GROUP BY name ORDER BY total DESC LIMIT 12
    ''').fetchall()

    # Publisher breakdown: total, read, unread
    pub_breakdown = conn.execute('''
        SELECT COALESCE(NULLIF(publisher,''),'Sin editorial') AS pub,
               COUNT(*) AS total,
               SUM(CASE WHEN status='read' THEN 1 ELSE 0 END) AS read_n,
               SUM(CASE WHEN status='unread' THEN 1 ELSE 0 END) AS unread_n,
               COALESCE(SUM(price),0) AS spent
        FROM comics GROUP BY pub ORDER BY total DESC LIMIT 15
    ''').fetchall()

    by_publisher = [[r['pub'], r['total']] for r in pub_breakdown]

    top_rated = conn.execute('''
        SELECT title,series,number,rating,price FROM comics
        WHERE rating>0 ORDER BY rating DESC, price DESC LIMIT 5
    ''').fetchall()

    top_authors = conn.execute('''
        SELECT COALESCE(NULLIF(author,''), NULLIF(writer,''), 'Sin autor') AS auth, COUNT(*) AS qty
        FROM comics WHERE (author!='' OR writer!='') GROUP BY auth ORDER BY qty DESC LIMIT 10
    ''').fetchall()

    rating_dist = conn.execute('SELECT rating, COUNT(*) AS qty FROM comics WHERE rating>0 GROUP BY rating ORDER BY rating').fetchall()
    rating_data = [dict(r for r in rating_dist if False)] # placeholder
    rating_counts = {r['rating']: r['qty'] for r in rating_dist}
    rating_data = [rating_counts.get(i,0) for i in range(1,6)]

    series_progress = conn.execute('''
        SELECT c.name, c.total_issues,
               COUNT(co.id) AS owned,
               SUM(CASE WHEN co.status='read' THEN 1 ELSE 0 END) AS read_count
        FROM collections c
        LEFT JOIN comics co ON co.collection_id=c.id
        WHERE c.total_issues > 0
        GROUP BY c.id ORDER BY (COUNT(co.id)*1.0/c.total_issues) DESC LIMIT 15
    ''').fetchall()

    series_read_ratio = conn.execute('''
        SELECT COALESCE(NULLIF(series,''), title) AS name,
               COUNT(*) AS total,
               SUM(CASE WHEN status='read' THEN 1 ELSE 0 END) AS read_n
        FROM comics GROUP BY name HAVING COUNT(*) > 1
        ORDER BY read_n*1.0/COUNT(*) DESC, COUNT(*) DESC LIMIT 12
    ''').fetchall()

    conn.close()
    return render_template('stats.html',
        total_spent=total_spent, total_comics=total_comics,
        read_count=read_count, unread_count=unread_count, avg_rating=avg_rating,
        comic_count=comic_count, manga_count=manga_count,
        comic_spent=comic_spent, manga_spent=manga_spent,
        by_series=[list(r) for r in by_series],
        pub_breakdown=[dict(r) for r in pub_breakdown],
        by_publisher=by_publisher,
        top_rated=top_rated,
        top_authors=[list(r) for r in top_authors],
        rating_data=rating_data,
        series_progress=[dict(r) for r in series_progress],
        series_read_ratio=[list(r) for r in series_read_ratio],
    )


# ── Settings ──────────────────────────────────────────────────────────────────
@app.route('/settings', methods=['GET','POST'])
def settings():
    if request.method == 'POST':
        set_config('cv_api_key', request.form.get('cv_api_key','').strip())
        flash('¡Configuración guardada!', 'success')
        return redirect(url_for('settings'))
    return render_template('settings.html', cv_api_key=get_config('cv_api_key'))


# ── Search / Import ───────────────────────────────────────────────────────────
@app.route('/search-import')
def search_import():
    has_key     = bool(get_config('cv_api_key'))
    conn        = get_db()
    collections = conn.execute('SELECT id,name FROM collections ORDER BY name').fetchall()
    pubs        = conn.execute('SELECT name FROM publishers ORDER BY name').fetchall()
    conn.close()
    return render_template('search_import.html', has_key=has_key,
                           collections=collections,
                           ar_publishers=[p['name'] for p in pubs])


@app.route('/api/cv-search')
def api_cv_search():
    api_key = get_config('cv_api_key')
    if not api_key:
        return jsonify({'error': 'Sin API key. Configurala en Ajustes.'}), 400
    q         = request.args.get('q','').strip()
    issue_num = request.args.get('issue','').strip()
    if not q: return jsonify({'results':[]})

    all_items = []
    for p in range(3):
        data = cv_get('search', {'query': q, 'resources': 'issue',
                                 'field_list': 'id,name,issue_number,volume,cover_date,image,deck',
                                 'limit': 100, 'offset': p*100})
        if not data or data.get('status_code') != 1:
            if p==0: return jsonify({'error': 'Error al consultar ComicVine. Verificá tu API key.'}), 502
            break
        page = data.get('results',[])
        all_items.extend(page)
        if p*100+100 >= int(data.get('number_of_total_results',0)): break

    results = []
    for item in all_items:
        fmt = fmt_issue(item)
        if issue_num and fmt['number'] != issue_num: continue
        results.append(fmt)
    return jsonify({'results': results, 'total': len(results)})


@app.route('/api/cv-import', methods=['POST'])
def api_cv_import():
    data       = request.get_json(force=True)
    cover_data = fetch_image(data.get('cover_hd') or data.get('cover_url'))
    publisher  = data.get('publisher','')
    if not publisher and data.get('cv_id'):
        detail = cv_get(f'issue/4000-{data["cv_id"]}', {'field_list': 'volume,publisher'})
        if detail and detail.get('results'):
            vol = detail['results'].get('volume') or {}
            publisher = vol.get('publisher',{}).get('name','') if isinstance(vol.get('publisher'),dict) else ''
    conn = get_db()
    conn.execute('''INSERT INTO comics (title,series,number,publisher,author,price,status,cover,rating,notes,collection_id,category,writer,artist)
        VALUES (?,?,?,?,?,?,?,?,0,?,?,?,?,?)''', (
        data.get('title',''), data.get('series',''), data.get('number',''),
        publisher, data.get('author',''),
        float(data.get('price',0) or 0), data.get('status','unread'),
        cover_data, data.get('notes',''),
        data.get('collection_id') or None,
        data.get('category','comic'), '', '',
    ))
    conn.commit(); conn.close()
    return jsonify({'ok': True, 'message': f'«{data.get("title")}» importado!'})



# ── MangaDex / AniList search ────────────────────────────────────────────────
@app.route('/api/manga-search')
def api_manga_search():
    q      = request.args.get('q','').strip()
    number = request.args.get('number','').strip()
    if not q: return jsonify({'results':[]})

    hdrs = {**CV_HEADERS, 'Referer': 'https://mangadex.org/'}
    results = []

    # ── MangaDex ─────────────────────────────────────────────────────────────
    try:
        url = ('https://api.mangadex.org/manga?title=' + urllib.parse.quote(q)
               + '&limit=20&includes[]=cover_art&order[relevance]=desc')
        with urllib.request.urlopen(urllib.request.Request(url, headers=hdrs), timeout=12) as r:
            data = json.loads(r.read())

        for m in data.get('data', []):
            mid   = m['id']
            attrs = m.get('attributes', {})
            t     = attrs.get('title', {})
            title = t.get('es') or t.get('es-la') or t.get('en') or t.get('ja-ro') or q

            alt_titles = attrs.get('altTitles', [])
            alt_es = next((list(a.values())[0] for a in alt_titles if 'es' in a or 'es-la' in a), '')

            # Fetch all volume covers
            cover_list = []
            try:
                curl = 'https://api.mangadex.org/cover?manga[]=' + mid + '&limit=100&order[volume]=asc'
                with urllib.request.urlopen(
                    urllib.request.Request(curl, headers=hdrs), timeout=10
                ) as rc:
                    cdata = json.loads(rc.read())
                cover_list = cdata.get('data', [])
            except Exception:
                crel = next((rel for rel in m.get('relationships',[]) if rel['type']=='cover_art'), None)
                if crel:
                    fname = (crel.get('attributes') or {}).get('fileName','')
                    if fname:
                        cover_list = [{'attributes': {'fileName': fname, 'volume': ''}}]

            if not cover_list:
                continue

            if number:
                matched = [c for c in cover_list
                           if str((c.get('attributes') or {}).get('volume','') or '').strip() == number.strip()]
                show = matched if matched else cover_list[:1]
            else:
                show = cover_list[:1]

            for c in show:
                fname = (c.get('attributes') or {}).get('fileName','')
                vol   = str((c.get('attributes') or {}).get('volume','') or '')
                if not fname: continue
                base = 'https://uploads.mangadex.org/covers/' + mid + '/' + fname
                num_label = (' #' + vol) if vol else ((' #' + number) if number else '')
                author_str = ', '.join(
                    rel.get('attributes',{}).get('name','')
                    for rel in m.get('relationships',[])
                    if rel['type'] in ('author','artist') and rel.get('attributes')
                )
                results.append({
                    'source':    'mangadex',
                    'title':     title + num_label,
                    'series':    title,
                    'number':    vol or number,
                    'publisher': '',
                    'author':    author_str,
                    'cover_url': base + '.256.jpg',
                    'cover_hd':  base + '.512.jpg',
                    'date':      str(attrs.get('year','') or ''),
                    'desc':      '',
                    'alt_title': alt_es,
                    'category':  'manga',
                })
    except Exception:
        pass

    # ── AniList ───────────────────────────────────────────────────────────────
    try:
        gql_query = (
            'query($s:String){Page(perPage:10){media(search:$s,type:MANGA,sort:SEARCH_MATCH){'
            'title{romaji english native}'
            'coverImage{large medium extraLarge}'
            'startDate{year}'
            'staff(perPage:4){edges{role node{name{full}}}}'
            '}}}'
        )
        gql = json.dumps({'query': gql_query, 'variables': {'s': q}}).encode()
        req = urllib.request.Request('https://graphql.anilist.co', data=gql,
            headers={**CV_HEADERS, 'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=10) as r:
            adata = json.loads(r.read())
        media_list = (adata.get('data') or {}).get('Page',{}).get('media') or []
        for m in media_list:
            t     = m.get('title',{})
            title = t.get('english') or t.get('romaji') or t.get('native','')
            imgs  = m.get('coverImage',{})
            cover = imgs.get('extraLarge') or imgs.get('large') or imgs.get('medium','')
            if not cover or not title: continue
            staff = m.get('staff',{}).get('edges',[])
            authors = ', '.join(
                e.get('node',{}).get('name',{}).get('full','')
                for e in staff
                if e.get('role','') in ('Story','Art','Story & Art')
            )
            year = (m.get('startDate') or {}).get('year','')
            results.append({
                'source':    'anilist',
                'title':     title + ((' #' + number) if number else ''),
                'series':    title,
                'number':    number,
                'publisher': '',
                'author':    authors,
                'cover_url': imgs.get('large','') or cover,
                'cover_hd':  cover,
                'date':      str(year) if year else '',
                'desc':      '',
                'alt_title': t.get('native',''),
                'category':  'manga',
            })
    except Exception:
        pass

    return jsonify({'results': results, 'total': len(results)})


@app.route('/api/manga-import', methods=['POST'])
def api_manga_import():
    data       = request.get_json(force=True)
    cover_data = fetch_image(data.get('cover_hd') or data.get('cover_url'))
    conn = get_db()
    try:
        conn.execute(
            'INSERT INTO comics'
            ' (title,series,number,publisher,author,price,status,cover,rating,notes,collection_id,category,writer,artist)'
            ' VALUES (?,?,?,?,?,?,?,?,0,?,?,?,?,?)',
            (
                data.get('title',''), data.get('series',''), data.get('number',''),
                data.get('publisher',''), data.get('author',''),
                float(data.get('price',0) or 0), data.get('status','unread'),
                cover_data, data.get('notes',''),
                data.get('collection_id') or None,
                'manga',
                data.get('author',''), '',
            )
        )
        conn.commit()
    except Exception as e:
        conn.close()
        return jsonify({'ok': False, 'message': str(e)}), 500
    conn.close()
    return jsonify({'ok': True, 'message': 'Manga importado: ' + data.get('title','')})


# ── Bulk Edit ─────────────────────────────────────────────────────────────────
@app.route('/api/bulk-edit', methods=['POST'])
def api_bulk_edit():
    data   = request.get_json(force=True)
    ids    = [int(x) for x in (data.get('ids') or []) if str(x).isdigit()]
    if not ids:
        return jsonify({'ok': False, 'msg': 'Sin cómics seleccionados'}), 400

    action = data.get('action','')
    fields = data.get('fields', {})
    conn   = get_db()
    ph     = ','.join('?' * len(ids))

    try:
        if action == 'delete':
            conn.execute('DELETE FROM comics WHERE id IN (%s)' % ph, ids)
            conn.commit()
            n = len(ids)
            return jsonify({'ok': True, 'msg': f'{n} cómic{"s" if n!=1 else ""} eliminado{"s" if n!=1 else ""}.', 'deleted': True})

        sets, params = [], []
        if fields:
            allowed = {'status','publisher','collection_id','category','rating'}
            for key, val in fields.items():
                if key not in allowed: continue
                if key == 'rating':
                    try: val = int(val)
                    except: val = 0
                    if val not in range(0,6): continue
                if key == 'collection_id':
                    val = int(val) if val and str(val).isdigit() else None
                if val == '': val = None
                sets.append(key + '=?'); params.append(val)
        else:
            value = data.get('value','')
            if   action == 'set_status':     sets.append('status=?');       params.append(value)
            elif action == 'set_publisher':  sets.append('publisher=?');    params.append(value.strip())
            elif action == 'set_collection':
                cid = int(value) if value and str(value).isdigit() else None
                sets.append('collection_id=?'); params.append(cid)
            elif action == 'set_category':   sets.append('category=?');     params.append(value)
            elif action == 'set_rating':     sets.append('rating=?');       params.append(int(value) if value else 0)

        if not sets:
            return jsonify({'ok': False, 'msg': 'Sin cambios'}), 400

        conn.execute('UPDATE comics SET %s WHERE id IN (%s)' % (', '.join(sets), ph), params + ids)
        conn.commit()
        n = len(ids)
        return jsonify({'ok': True, 'msg': f'{n} cómic{"s" if n!=1 else ""} actualizado{"s" if n!=1 else ""}.'})
    except Exception as e:
        conn.rollback()
        return jsonify({'ok': False, 'msg': str(e)}), 500
    finally:
        conn.close()


# ── Bulk import confirm (review table before saving) ─────────────────────────
@app.route('/api/bulk-import-confirm', methods=['POST'])
def api_bulk_import_confirm():
    data  = request.get_json(force=True)
    items = data.get('items', [])
    if not items:
        return jsonify({'ok': False, 'msg': 'Sin items'}), 400
    conn = get_db()
    saved = 0
    for item in items:
        if not item.get('_include', True): continue
        cover_data = fetch_image(item.get('cover_hd') or item.get('cover_url'))
        try:
            conn.execute(
                'INSERT INTO comics'
                ' (title,series,number,publisher,author,price,status,cover,rating,notes,collection_id,category,writer,artist)'
                ' VALUES (?,?,?,?,?,?,?,?,0,?,?,?,?,?)',
                (
                    item.get('title',''), item.get('series',''), item.get('number',''),
                    item.get('publisher',''), item.get('author',''),
                    float(item.get('price',0) or 0), item.get('status','unread'),
                    cover_data, item.get('notes',''),
                    item.get('collection_id') or None,
                    item.get('category','comic'),
                    item.get('author',''), '',
                )
            )
            saved += 1
        except Exception: pass
    conn.commit(); conn.close()
    return jsonify({'ok': True, 'saved': saved,
                    'msg': str(saved) + ' cómic' + ('s' if saved!=1 else '') + ' importado' + ('s' if saved!=1 else '') + '.'})


# ── Find & Replace ────────────────────────────────────────────────────────────
@app.route('/api/find-replace', methods=['POST'])
def api_find_replace():
    import re as _re
    data    = request.get_json(force=True)
    field   = data.get('field','')
    find    = data.get('find','')
    replace = data.get('replace','')
    cs      = data.get('case_sensitive', False)
    preview = data.get('preview', False)
    if field not in ('title','series','publisher'):
        return jsonify({'ok': False, 'msg': 'Campo inválido'}), 400
    if not find:
        return jsonify({'ok': False, 'msg': 'El texto a buscar no puede estar vacío'}), 400
    conn = get_db()
    rows = conn.execute(
        f'SELECT id, title, series, publisher FROM comics WHERE {field} LIKE ?',
        (f'%{find}%',)
    ).fetchall()
    if not cs:
        find_l = find.lower()
        rows = [r for r in rows if find_l in (r[field] or '').lower()]
    else:
        rows = [r for r in rows if find in (r[field] or '')]
    if preview:
        conn.close()
        out = []
        for r in rows[:50]:
            old = r[field] or ''
            new = _re.sub(_re.escape(find), replace, old, flags=0 if cs else _re.IGNORECASE)
            out.append({'id':r['id'],'title':r['title'],'series':r['series'],'old':old,'new':new})
        return jsonify({'ok':True,'count':len(rows),'preview':out})
    updated = 0
    for r in rows:
        old = r[field] or ''
        new = _re.sub(_re.escape(find), replace, old, flags=0 if cs else _re.IGNORECASE)
        if new != old:
            conn.execute(f'UPDATE comics SET {field}=? WHERE id=?', (new, r['id']))
            updated += 1
    conn.commit(); conn.close()
    return jsonify({'ok':True,'updated':updated,
                    'msg': str(updated) + ' cómic' + ('s' if updated!=1 else '') + ' actualizado' + ('s' if updated!=1 else '') + '.'})


@app.route('/api/set-cover', methods=['POST'])
def api_set_cover():
    data      = request.get_json(force=True)
    comic_id  = data.get('comic_id')
    cover_url = data.get('cover_url','')
    if not comic_id:
        return jsonify({'ok': False, 'msg': 'Sin ID'}), 400
    cover_data = fetch_image(cover_url)
    if not cover_data:
        return jsonify({'ok': False, 'msg': 'No se pudo descargar la imagen'}), 502
    conn = get_db()
    conn.execute('UPDATE comics SET cover=? WHERE id=?', (cover_data, comic_id))
    conn.commit(); conn.close()
    return jsonify({'ok': True})


@app.route('/api/set-cover-b64', methods=['POST'])
def api_set_cover_b64():
    import base64
    data     = request.get_json(force=True)
    comic_id = data.get('comic_id')
    b64      = data.get('image_b64','')
    mime     = data.get('mime','image/jpeg')
    if not comic_id or not b64:
        return jsonify({'ok': False, 'msg': 'Datos incompletos'}), 400
    try:
        cover_data = base64.b64decode(b64)
    except Exception as e:
        return jsonify({'ok': False, 'msg': 'Imagen inválida'}), 400
    conn = get_db()
    conn.execute('UPDATE comics SET cover=? WHERE id=?', (cover_data, comic_id))
    conn.commit(); conn.close()
    return jsonify({'ok': True})

# ── Cover search ──────────────────────────────────────────────────────────────
@app.route('/api/cover-search')
def api_cover_search():
    q      = request.args.get('q','').strip()
    series = request.args.get('series','').strip()
    number = request.args.get('number','').strip()
    if not q and not series: return jsonify({'results':[]})
    return jsonify({'results': search_cover_images(q, series=series, number=number)})


# ── Publishers ────────────────────────────────────────────────────────────────
@app.route('/publishers', methods=['GET','POST'])
def publishers():
    conn = get_db()
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            name = request.form.get('name','').strip()
            if name:
                try:
                    conn.execute('INSERT INTO publishers (name,type,country,notes) VALUES (?,?,?,?)',
                                 (name, request.form.get('type','publisher'),
                                  request.form.get('country','').strip(),
                                  request.form.get('notes','').strip()))
                    conn.commit(); flash(f'«{name}» agregada.', 'success')
                except Exception: flash('Ese nombre ya existe.', 'warning')
        elif action == 'delete':
            pid = request.form.get('id')
            if pid:
                conn.execute('DELETE FROM publishers WHERE id=?', (pid,))
                conn.commit(); flash('Eliminada.', 'warning')
        elif action == 'edit':
            pid = request.form.get('id'); name = request.form.get('name','').strip()
            if pid and name:
                conn.execute('UPDATE publishers SET name=?,type=?,country=?,notes=? WHERE id=?',
                             (name, request.form.get('type','publisher'),
                              request.form.get('country','').strip(),
                              request.form.get('notes','').strip(), pid))
                conn.commit(); flash('Actualizada.', 'success')
        conn.close()
        return redirect(url_for('publishers'))

    pubs = conn.execute('SELECT * FROM publishers ORDER BY type, name').fetchall()
    # Breakdown per publisher
    pub_stats = conn.execute('''
        SELECT COALESCE(NULLIF(publisher,''),'Sin editorial') AS pub,
               COUNT(*) AS total,
               SUM(CASE WHEN status='read' THEN 1 ELSE 0 END) AS read_n,
               SUM(CASE WHEN status='unread' THEN 1 ELSE 0 END) AS unread_n,
               COALESCE(SUM(price),0) AS spent
        FROM comics GROUP BY pub ORDER BY total DESC
    ''').fetchall()
    conn.close()
    return render_template('publishers.html', publishers=pubs,
                           pub_stats=[dict(r) for r in pub_stats])


@app.route('/api/publishers')
def api_publishers():
    conn = get_db()
    pubs = conn.execute('SELECT name, type FROM publishers ORDER BY name').fetchall()
    conn.close()
    return jsonify([dict(p) for p in pubs])


# ── Creators (writers / artists) ──────────────────────────────────────────────
@app.route('/creators', methods=['GET','POST'])
def creators():
    conn = get_db()
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'add':
            name = request.form.get('name','').strip()
            if name:
                try:
                    conn.execute('INSERT INTO creators (name,role,notes) VALUES (?,?,?)',
                                 (name, request.form.get('role','both'),
                                  request.form.get('notes','').strip()))
                    conn.commit(); flash(f'«{name}» agregado.', 'success')
                except Exception: flash('Ese nombre ya existe.', 'warning')
        elif action == 'delete':
            cid = request.form.get('id')
            if cid:
                conn.execute('DELETE FROM creators WHERE id=?', (cid,))
                conn.commit(); flash('Eliminado.', 'warning')
        elif action == 'edit':
            cid = request.form.get('id'); name = request.form.get('name','').strip()
            if cid and name:
                conn.execute('UPDATE creators SET name=?,role=?,notes=? WHERE id=?',
                             (name, request.form.get('role','both'),
                              request.form.get('notes','').strip(), cid))
                conn.commit(); flash('Actualizado.', 'success')
        conn.close()
        return redirect(url_for('creators'))
    all_creators = conn.execute('SELECT * FROM creators ORDER BY name').fetchall()
    conn.close()
    return render_template('creators.html', creators=all_creators)


@app.route('/api/creators')
def api_creators():
    conn = get_db()
    c = conn.execute('SELECT name, role FROM creators ORDER BY name').fetchall()
    conn.close()
    return jsonify([dict(x) for x in c])


# ── API: suggest collections by title ─────────────────────────────────────────
@app.route('/api/collections-suggest')
def api_collections_suggest():
    q = request.args.get('q','').strip()
    conn = get_db()
    if q:
        rows = conn.execute(
            'SELECT id, name FROM collections WHERE name LIKE ? ORDER BY name LIMIT 8',
            (f'%{q}%',)
        ).fetchall()
    else:
        rows = conn.execute('SELECT id, name FROM collections ORDER BY name LIMIT 20').fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])




# ── Bulk Add ───────────────────────────────────────────────────────────────
@app.route('/bulk-add', methods=['GET', 'POST'])
def bulk_add():

    conn = get_db()

    if request.method == 'POST':

        series = request.form.get('series', '').strip()
        start_num = int(request.form.get('num_from') or request.form.get('start_number') or 1)
        end_num   = int(request.form.get('num_to')   or request.form.get('end_number')   or 1)
        if start_num > end_num: end_num = start_num

        title_pattern = request.form.get(
            'title_pattern',
            '{series} #{num}'
        )

        publisher = request.form.get('publisher', '').strip()
        price = float(request.form.get('price', 0) or 0)

        status = request.form.get('status', 'unread')
        category = request.form.get('category', 'comic')

        collection_id = request.form.get('collection_id') or None

        for num in range(start_num, end_num + 1):

            title = (
                title_pattern
                .replace('{series}', series)
                .replace('{num}', str(num))
            )

            conn.execute("""
                INSERT INTO comics (
                    title,
                    series,
                    number,
                    publisher,
                    price,
                    purchase_price,
                    current_price,
                    status,
                    category,
                    collection_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                title,
                series,
                str(num),
                publisher,
                price,
                price,
                price,
                status,
                category,
                collection_id
            ))

            # capture the inserted id
            try:
                new_id = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
            except Exception:
                new_id = None
            if 'inserted_ids' not in locals():
                inserted_ids = []
            if new_id:
                inserted_ids.append(int(new_id))

        conn.commit()
        # If we collected inserted IDs, redirect to bulk covers for further assignment
        ids_param = ','.join(str(x) for x in (inserted_ids if 'inserted_ids' in locals() else []))
        conn.close()

        flash(f'Se agregaron {end_num - start_num + 1} tomos.', 'success')

        if ids_param:
            return redirect(url_for('bulk_covers', ids=ids_param, series=series))
        return redirect(url_for('index'))

    collections = conn.execute(
        'SELECT id, name FROM collections ORDER BY name'
    ).fetchall()

    conn.close()

    return render_template(
        'bulk_add.html',
        collections=collections
    )


# ── Bulk Price Update ──────────────────────────────────────────────────────
@app.route('/bulk-price-update', methods=['GET', 'POST'])
def bulk_price_update():
    conn = get_db()

    if request.method == 'POST':
        action = request.form.get('action','save')

        # ── Price find-and-replace ─────────────────────────────────────────
        if action == 'price_replace':
            from_price = request.form.get('from_price','').strip()
            to_price   = request.form.get('to_price','').strip()
            pub_filter = request.form.get('pub_filter','').strip()
            if from_price and to_price:
                try:
                    fp, tp = float(from_price), float(to_price)
                    q = 'UPDATE comics SET price=? WHERE ROUND(price,2)=ROUND(?,2)'
                    p = [tp, fp]
                    if pub_filter:
                        q += ' AND publisher=?'; p.append(pub_filter)
                    cur = conn.execute(q, p)
                    conn.commit()
                    flash(f'✅ {cur.rowcount} precio{"s" if cur.rowcount!=1 else ""} cambiado{"s" if cur.rowcount!=1 else ""}: ${int(fp):,} → ${int(tp):,}', 'success')
                except Exception as e:
                    flash(f'Error: {e}', 'warning')
            conn.close()
            return redirect(url_for('bulk_price_update',
                publisher=request.form.get('pub_filter',''),
                series=request.form.get('_series','')))

        # ── Multi-field row save ───────────────────────────────────────────
        ids    = request.form.getlist('comic_ids')
        form   = request.form.to_dict()
        updated = 0
        for cid in ids:
            fields, vals = [], []
            price_val = form.get(f'price_{cid}','').strip()
            if price_val != '':
                try: fields.append('price=?'); vals.append(float(price_val))
                except ValueError: pass
            pub_val = form.get(f'publisher_{cid}','NOTSET').strip()
            if pub_val != 'NOTSET' and pub_val != '':
                fields.append('publisher=?'); vals.append(pub_val)
            status_val = form.get(f'status_{cid}','').strip()
            if status_val in ('read','unread'):
                fields.append('status=?'); vals.append(status_val)
            cat_val = form.get(f'category_{cid}','').strip()
            if cat_val in ('comic','manga'):
                fields.append('category=?'); vals.append(cat_val)
            if fields:
                try:
                    conn.execute(f'UPDATE comics SET {", ".join(fields)} WHERE id=?', vals+[int(cid)])
                    updated += 1
                except Exception:
                    pass
        conn.commit(); conn.close()
        flash(f'✅ {updated} cómic{"s" if updated!=1 else ""} actualizado{"s" if updated!=1 else ""}.', 'success')
        return redirect(url_for('bulk_price_update',
                                search=request.form.get('_search',''),
                                series=request.form.get('_series',''),
                                publisher=request.form.get('_publisher','')))

    # ── GET — filters ──────────────────────────────────────────────────────
    PER_PAGE  = 50
    page      = max(1, int(request.args.get('page',1) or 1))
    search    = request.args.get('search','').strip()
    series    = request.args.get('series','')
    publisher = request.args.get('publisher','')
    category  = request.args.get('category','')
    price_min = request.args.get('price_min','').strip()
    price_max = request.args.get('price_max','').strip()
    price_exact = request.args.get('price_exact','').strip()

    where = 'WHERE 1=1'; p = []
    if search:    where += ' AND (title LIKE ? OR series LIKE ?)'; p += [f'%{search}%']*2
    if series:    where += ' AND series=?';                        p.append(series)
    if publisher: where += ' AND publisher=?';                     p.append(publisher)
    if category:  where += " AND COALESCE(category,'comic')=?";   p.append(category)
    if price_exact:
        try:    where += ' AND ROUND(price,2)=ROUND(?,2)'; p.append(float(price_exact))
        except: pass
    else:
        if price_min:
            try:    where += ' AND price>=?'; p.append(float(price_min))
            except: pass
        if price_max:
            try:    where += ' AND price<=?'; p.append(float(price_max))
            except: pass

    total  = conn.execute(f'SELECT COUNT(*) FROM comics {where}', p).fetchone()[0]
    pages  = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    page   = min(page, pages)

    comics      = conn.execute(f'SELECT * FROM comics {where} ORDER BY series, CAST(number AS INTEGER), title LIMIT ? OFFSET ?',
                               p + [PER_PAGE, (page-1)*PER_PAGE]).fetchall()
    series_list = conn.execute("SELECT DISTINCT series FROM comics WHERE series!='' ORDER BY series").fetchall()
    pub_list    = conn.execute("SELECT DISTINCT publisher FROM comics WHERE publisher!='' ORDER BY publisher").fetchall()
    all_pubs    = conn.execute('SELECT name FROM publishers ORDER BY name').fetchall()

    # Price groups for quick-select (common prices in collection)
    price_groups = conn.execute(
        'SELECT ROUND(price,0) AS pr, COUNT(*) AS qty FROM comics WHERE price>0 GROUP BY pr ORDER BY qty DESC LIMIT 15'
    ).fetchall()

    conn.close()
    return render_template('bulk_price_update.html',
                           comics=comics, series_list=series_list,
                           pub_list=pub_list, all_pubs=[r['name'] for r in all_pubs],
                           price_groups=[dict(r) for r in price_groups],
                           search=search, selected_series=series,
                           selected_publisher=publisher, selected_category=category,
                           price_exact=price_exact, price_min=price_min, price_max=price_max,
                           page=page, pages=pages, total=total, per_page=PER_PAGE)
# ── UX: toggle status ─────────────────────────────────────────────────────────
@app.route('/api/toggle-status/<int:comic_id>', methods=['POST'])
def api_toggle_status(comic_id):
    conn  = get_db()
    comic = conn.execute('SELECT status FROM comics WHERE id=?', (comic_id,)).fetchone()
    if not comic: conn.close(); return jsonify({'error': 'not found'}), 404
    new_status = 'read' if comic['status'] == 'unread' else 'unread'
    conn.execute('UPDATE comics SET status=? WHERE id=?', (new_status, comic_id))
    conn.commit(); conn.close()
    return jsonify({'status': new_status})


# ── UX: set rating ─────────────────────────────────────────────────────────────
@app.route('/api/set-rating/<int:comic_id>', methods=['POST'])
def api_set_rating(comic_id):
    rating = int(request.get_json(force=True).get('rating', 0))
    rating = max(0, min(5, rating))
    conn   = get_db()
    conn.execute('UPDATE comics SET rating=? WHERE id=?', (rating, comic_id))
    conn.commit(); conn.close()
    return jsonify({'rating': rating})


# ── UX: comic detail (quick view) ─────────────────────────────────────────────
@app.route('/api/comic/<int:comic_id>')
def api_comic_detail(comic_id):
    conn  = get_db()
    c     = conn.execute('SELECT * FROM comics WHERE id=?', (comic_id,)).fetchone()
    conn.close()
    if not c: return jsonify({'error': 'not found'}), 404
    return jsonify({
        'id': c['id'], 'title': c['title'], 'series': c['series'] or '',
        'number': c['number'] or '', 'publisher': c['publisher'] or '',
        'writer': c['writer'] or c['author'] or '', 'artist': c['artist'] or '',
        'price': c['price'] or 0, 'status': c['status'],
        'rating': c['rating'] or 0, 'notes': c['notes'] or '',
        'category': c['category'] or 'comic',
        'has_cover': bool(c['cover']),
        'created_at': c['created_at'] or '',
    })


# ── UX: duplicate comic ────────────────────────────────────────────────────────
@app.route('/api/duplicate/<int:comic_id>', methods=['POST'])
def api_duplicate(comic_id):
    conn  = get_db()
    c     = conn.execute('SELECT * FROM comics WHERE id=?', (comic_id,)).fetchone()
    if not c: conn.close(); return jsonify({'error': 'not found'}), 404
    # Increment number if numeric
    try:   new_num = str(int(c['number']) + 1)
    except: new_num = (c['number'] or '') + ' (copia)'
    new_title = f"{c['series'] or c['title']} #{new_num}" if c['series'] else f"{c['title']} (copia)"
    conn.execute('''INSERT INTO comics
        (title,series,number,publisher,author,writer,artist,price,status,cover,rating,notes,collection_id,category)
        VALUES (?,?,?,?,?,?,?,?,?,?,0,'',?,?)''', (
        new_title, c['series'] or '', new_num, c['publisher'] or '',
        c['author'] or '', c['writer'] or '', c['artist'] or '',
        c['price'] or 0, 'unread', c['cover'], c['collection_id'], c['category'] or 'comic'))
    new_id = conn.execute('SELECT last_insert_rowid()').fetchone()[0]
    conn.commit(); conn.close()
    return jsonify({'ok': True, 'new_id': new_id, 'title': new_title})



@app.route('/find-replace')
def find_replace_page():
    return render_template('find_replace.html')

# ── API: price replace preview ────────────────────────────────────────────────
@app.route('/api/price-replace-preview')
def api_price_replace_preview():
    try:
        from_price = float(request.args.get('from', 0))
        to_price   = float(request.args.get('to', 0))
    except ValueError:
        return jsonify({'count': 0})
    pub = request.args.get('publisher', '').strip()
    conn = get_db()
    q = 'SELECT COUNT(*) FROM comics WHERE ROUND(price,2)=ROUND(?,2)'
    p = [from_price]
    if pub:
        q += ' AND publisher=?'; p.append(pub)
    count = conn.execute(q, p).fetchone()[0]
    conn.close()
    return jsonify({'count': count, 'from': from_price, 'to': to_price})



@app.route('/bulk-covers')
def bulk_covers():
    ids_str = request.args.get('ids','')
    series  = request.args.get('series','')
    if not ids_str: return redirect(url_for('index'))
    ids = [int(x) for x in ids_str.split(',') if x.strip().isdigit()]
    if not ids: return redirect(url_for('index'))
    conn = get_db()
    ph   = ','.join('?'*len(ids))
    comics = conn.execute(
        f'SELECT id, title, series, number, cover FROM comics WHERE id IN ({ph}) ORDER BY CAST(number AS INTEGER)',
        ids
    ).fetchall()
    conn.close()
    return render_template('bulk_covers.html', comics=comics, series=series, ids=ids_str)

# ── Launcher ──────────────────────────────────────────────────────────────────
def open_browser():
    import time; time.sleep(1.2)
    webbrowser.open('http://127.0.0.1:5000')

if __name__ == '__main__':
    init_db()
    threading.Thread(target=open_browser, daemon=True).start()
    app.run(debug=False, port=5000, use_reloader=False)
