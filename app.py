import json
import random
import time
from flask import Flask, send_from_directory, abort, request, redirect, url_for
from werkzeug.exceptions import NotFound
import os
import requests

app = Flask(__name__)

# Define the static directory path
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')

# Create static directory if it doesn't exist
os.makedirs(STATIC_DIR, exist_ok=True)

# Define storage directory for persisted JSON
STORAGE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')

# Create directories if they don't exist
os.makedirs(STORAGE_DIR, exist_ok=True)

# Per-device state (keyed by box_mac). Several boxes can use one portal
# without overwriting each other's settings.
DEVICES_DIR = os.path.join(STORAGE_DIR, 'devices')
os.makedirs(DEVICES_DIR, exist_ok=True)


@app.after_request
def _no_cache_for_app_shell(response):
    """Always give the box the current JS: firmware browsers cache it hard."""
    path = request.path
    if path in ('/', '/initial.js', '/beta.js') or path.endswith(('.html', '.js')):
        response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    return response


# Keys that belong to the session/profile part of a Fork Player export,
# not to the flat user settings.
SESSION_KEYS = ('config', 'fav', 'search')

# Keys that come from the "mt" block. They are not user settings and must not
# overwrite real settings (e.g. "country" is sent both as a setting and as mt).
MT_KEYS = ('mt', 'gid', 'tgid', 'is_subscribed', 'payd', 'err', 'dom',
           'merr', 'ip', 'city', 'ex', 'timestamp', 'referer')


def _is_cloudflare_key(key):
    return 'cloudflare' in key


def _split_export(data):
    """Split a fexport payload into settings, session and cloudflare parts."""
    settings, session, cloudflare = {}, {}, {}
    has_mt = 'mt' in data
    for key, value in data.items():
        if key in SESSION_KEYS:
            session[key] = value
        elif _is_cloudflare_key(key):
            cloudflare[key] = value
        elif key in MT_KEYS:
            continue
        elif has_mt and key == 'country':
            # in exports that carry an mt block "country" is the geo country,
            # not the user setting (which is "0"/"1"/...)
            continue
        else:
            settings[key] = value
    return settings, session, cloudflare


def _load_json(name, default):
    path = os.path.join(STORAGE_DIR, name)
    try:
        if os.path.exists(path):
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception as e:
        # Do not silently overwrite a damaged file with defaults: keep it for
        # inspection so data can be restored manually.
        print(f'load json error ({name}): {e}')
        try:
            os.replace(path, path + '.corrupt')
        except Exception:
            pass
    # write default back for future
    try:
        _save_json(name, default)
    except Exception:
        pass
    return default


def _save_json(name, data):
    """Atomically write JSON so a power cut cannot leave a truncated file."""
    path = os.path.join(STORAGE_DIR, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = path + '.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)
    try:
        dir_fd = os.open(STORAGE_DIR, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        pass


def _device_key(box_mac):
    """Turn box_mac into a safe per-device file name."""
    raw = str(box_mac or '').strip().lower()
    safe = ''.join(ch for ch in raw if ch.isalnum() or ch in '-_.')[:64]
    return safe or '_default'


def _device_name(device_key):
    return os.path.join('devices', device_key + '.json')


def _load_device_state(device_key):
    """Load state for one box, seeding it from the legacy global files once."""
    name = _device_name(device_key)
    if os.path.exists(os.path.join(STORAGE_DIR, name)):
        state = _load_json(name, {})
        if isinstance(state, dict):
            return state

    # First visit for this box: take over the data saved by older builds.
    legacy = _load_json('settings.json', {})
    if not isinstance(legacy, dict):
        legacy = {}
    session = _load_json('session.json', {})
    if not isinstance(session, dict):
        session = {}
    for key in SESSION_KEYS:
        if key not in session and key in legacy:
            session[key] = legacy[key]
    settings = {
        key: value for key, value in legacy.items()
        if key not in SESSION_KEYS and key not in MT_KEYS
        and not _is_cloudflare_key(key)
    }
    cloudflare = _load_json('cloudflare.json', {})
    if not isinstance(cloudflare, dict):
        cloudflare = {}
    shortcuts = _load_json('shortcuts.json', [])
    if not isinstance(shortcuts, list):
        shortcuts = []
    bookmarks = _load_json('bookmarks.json', [])
    return {
        'settings': settings,
        'session': session,
        'cloudflare': cloudflare,
        'shortcuts': shortcuts,
        'bookmarks': bookmarks,
        'segments': None,
    }


def _save_device_state(device_key, state):
    _save_json(_device_name(device_key), state)


def _parse_segments(raw):
    """Split a fexport body into the 38 positional segments used by Fork Player."""
    if not raw:
        return []
    if raw.startswith('#POST'):
        raw = raw[len('#POST'):]
    return raw.split('[-..-]')


def _segment_json(segments, index, default=None):
    try:
        return json.loads(segments[index])
    except Exception:
        return default


def _log_request(action, device_key, extra=None):
    entry = {
        'time': int(time.time()),
        'action': action,
        'device': device_key,
    }
    if isinstance(extra, dict):
        entry.update(extra)
    try:
        with open(os.path.join(STORAGE_DIR, 'requests.jsonl'), 'a', encoding='utf-8') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except Exception:
        pass


@app.route('/debug/state')
def debug_state():
    """Small diagnostics page: what is stored per box and last requests."""
    devices = {}
    try:
        for name in sorted(os.listdir(DEVICES_DIR)):
            if not name.endswith('.json'):
                continue
            state = _load_json(os.path.join('devices', name), {})
            if not isinstance(state, dict):
                continue
            settings = state.get('settings') or {}
            devices[name[:-5]] = {
                'updated': state.get('updated'),
                'settings_count': len(settings),
                'name': settings.get('name'),
                'quality': settings.get('quality'),
                'fon': settings.get('fon'),
                'ts': settings.get('ts'),
                'has_segments': bool(state.get('segments')),
            }
    except Exception as e:
        devices = {'error': str(e)}

    requests_tail = []
    try:
        path = os.path.join(STORAGE_DIR, 'requests.jsonl')
        if os.path.exists(path):
            with open(path, 'r', encoding='utf-8') as f:
                requests_tail = [json.loads(line) for line in f.readlines()[-50:] if line.strip()]
    except Exception as e:
        requests_tail = [{'error': str(e)}]

    return json.dumps({'devices': devices, 'requests': requests_tail},
                      ensure_ascii=False, indent=2), 200, {
        'Content-Type': 'application/json; charset=utf-8'
    }


@app.route('/')
def index():
    """Serve index.html if it exists, otherwise show a directory listing"""
    index_path = os.path.join(STATIC_DIR, 'index.html')
    if os.path.exists(index_path):
        return send_from_directory(STATIC_DIR, 'index.html')
    else:
        # List all files in the static directory
        try:
            files = os.listdir(STATIC_DIR)
            file_list = '<br>'.join([f'<a href="/static/{f}">{f}</a>' for f in files])
            return f'''
            <h1>Static Files</h1>
            <p>Files in /static directory:</p>
            {file_list}
            '''
        except:
            return '<h1>Static Directory</h1><p>No files found</p>'

@app.route('/<path:filename>')
def serve_static(filename):
    """Serve static files from the /static directory"""
    try:
        return send_from_directory(STATIC_DIR, filename)
    except FileNotFoundError:
        abort(404)

@app.route('/fimg/<path:filename>')
def serve_imgs(filename):
    """Serve static images from the /static/fimg directory"""
    try:
        return send_from_directory(STATIC_DIR+"/fimg/", filename)
    except NotFound:
        img = requests.get("http://staticdata.appfxml.com/staticfiles/fimg/"+filename)
        if img.status_code == 200:
            with open(STATIC_DIR+"/fimg/"+filename, "wb") as fl:
                fl.write(img.content)
            return redirect(url_for('serve_imgs', filename=filename))
        else:
            abort(404)

@app.errorhandler(404)
def not_found(e):
    return '<h1>404 - File Not Found</h1><p>The requested file does not exist.</p>', 404

@app.route('/curl/command/', methods=['GET'])
def curl_command():
    """
    Эндпоинт для обработки curl запросов
    Пример: /curl/command/?uri=ping
    """
    # Получаем параметр uri
    uri = request.args.get('uri', '')
    
    # Получаем IP адрес клиента
    client_ip = request.remote_addr
    
    # Если запрос через прокси, берем реальный IP
    if request.headers.get('X-Forwarded-For'):
        client_ip = request.headers.get('X-Forwarded-For').split(',')[0]
    
    # Генерируем случайное число (аналог 1782234384)
    random_number = int(str(time.time()).split(".")[0])
    
    # Формируем ответ в нужном формате
    if uri == 'ping':
        response_text = f"OK={random_number}={client_ip}"
    else:
        response_text = f"ERROR=Unknown command: {uri}"
    
    # Возвращаем ответ с правильными заголовками
    return response_text, 200, {
        'Content-Type': 'text/plain',
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Methods': 'GET, OPTIONS',
        'Access-Control-Allow-Headers': 'Content-Type'
    }

@app.route('/browseraccount/', methods=['GET', 'OPTIONS', 'POST'])
def browser_account():
    if request.method == 'OPTIONS':
        return '', 200, {
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type'
        }
    
    # Получаем параметры
    do = request.args.get('do', '')
    box_mac = request.args.get('box_mac', '')
    initial = request.args.get('initial', None)
    platform = request.args.get('platform', 'mag')
    country = request.args.get('country', 'RU')
    tvp = request.args.get('tvp', '0')
    hw = request.args.get('hw', '1.4')
    cors = request.args.get('cors', 'mag')
    box_client = request.args.get('box_client', 'lg')
    cookie_gid = request.args.get('cookie[gid]', '')
    post_data = {}
    raw_data = ''
    if request.method == 'POST':
        if request.is_json:
            post_data = request.get_json()
        else:
            # Пытаемся распарсить данные с разделителями [-..-]
            raw_data = request.get_data(as_text=True)
            if raw_data:
                # Извлекаем JSON данные между разделителями
                import re
                json_parts = re.findall(r'\[-\.\.-\]({.*?})(?=\[-\.\.-\]|$)', raw_data, re.DOTALL)
                for part in json_parts:
                    try:
                        data = json.loads(part)
                        if isinstance(data, dict):
                            post_data.update(data)
                    except:
                        pass

    # Извлекаем имя пользователя из initial
    if initial and '|' in initial:
        username = initial.split('|')[-1]
    else:
        username = 'Mag_User'

    # Handle fexport requests (persist incoming data)
    if do == 'fexport':
        try:
            print(post_data)
            device_key = _device_key(box_mac)
            state = _load_device_state(device_key)
            segments = _parse_segments(raw_data)

            # Prefer the positional segments: they are exactly what the client
            # will read back on the next fimport.
            seg_settings = _segment_json(segments, 3, {})
            seg_glstart = _segment_json(segments, 1, {})
            seg_storage = _segment_json(segments, 31, {})
            seg_shortcuts = _segment_json(segments, 5, None)
            seg_bookmarks = _segment_json(segments, 24, None)

            # Fall back to the merged flat payload for older clients.
            new_settings, new_session, new_cloudflare = _split_export(post_data)
            if isinstance(seg_settings, dict):
                part_settings, part_session, part_cloudflare = _split_export(seg_settings)
                new_settings.update(part_settings)
                new_session.update(part_session)
                new_cloudflare.update(part_cloudflare)
            if isinstance(seg_glstart, dict):
                for key in SESSION_KEYS:
                    if key in seg_glstart:
                        new_session[key] = seg_glstart[key]
            if isinstance(seg_storage, dict):
                for key, value in seg_storage.items():
                    if _is_cloudflare_key(key):
                        new_cloudflare[key] = value

            # Merge instead of replacing: a partial export must not erase data
            # that was saved by a previous export.
            settings = state.get('settings') or {}
            if not isinstance(settings, dict):
                settings = {}
            # Clean legacy pollution (mt block, cloudflare and session keys).
            for key in list(settings):
                if key in MT_KEYS or key in SESSION_KEYS or _is_cloudflare_key(key):
                    settings.pop(key, None)
            country_value = settings.get('country')
            if (isinstance(country_value, str) and len(country_value) == 2
                    and country_value.isalpha() and country_value.isupper()):
                settings.pop('country', None)
            settings.update(new_settings)
            state['settings'] = settings

            session = state.get('session') or {}
            if not isinstance(session, dict):
                session = {}
            session.update(new_session)
            state['session'] = session

            cloudflare = state.get('cloudflare') or {}
            if not isinstance(cloudflare, dict):
                cloudflare = {}
            cloudflare.update(new_cloudflare)
            state['cloudflare'] = cloudflare

            if isinstance(seg_shortcuts, list):
                state['shortcuts'] = seg_shortcuts
            if seg_bookmarks is not None:
                state['bookmarks'] = seg_bookmarks
            if segments:
                state['segments'] = segments
            state['updated'] = int(time.time())
            _save_device_state(device_key, state)

            _log_request('fexport', device_key, {
                'from': request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0],
                'mode': request.args.get('mode') or request.args.get('v') or '',
                'jsv': request.args.get('jsv') or '',
                'platform': platform,
                'name': settings.get('name'),
                'quality': settings.get('quality'),
                'fon': settings.get('fon'),
                'settings_count': len(settings),
                'segments': len(segments),
            })

            exports = _load_json('exports.json', [])
            if not isinstance(exports, list):
                exports = []
            exports.append({
                'time': int(time.time()),
                'device': device_key,
                'from': request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0],
                'data': post_data
            })
            _save_json('exports.json', exports[-200:])
        except Exception as e:
            print('fexport save error', e)
            # fall through to return minimal response

        # build response similar to provided example
        try:
            raw = json.dumps(post_data, ensure_ascii=False)
            size = len(raw.encode('utf-8'))
        except Exception:
            size = 0

        resp = {
            "align": "center",
            "style": {
                "cssid": {
                    "site": {"fontFamily": "Lato, sans-serif", "background": "#16358f"},
                    "infoList": {"marginLeft": "70px", "width": "500px"}
                }
            },
            "css": "#infoList {background: #586367;width: 500px;margin-left: 20px; } .description{background: #586367;width: 599px;}",
            "before": "<div style=\"margin:34px auto;height: 19px;\">http://cloudflare.appinfo.su</div>\n<div style=\"margin:15px auto;width:95%; height:100%;background: #586367; padding-bottom: 63px;padding-left: 12px;padding-right: 11px;padding-top: 26px;\">",
            "icon": "http://appfxml.com/msx/fork2m.png",
            "channels": [
                {
                    "title": "Экспорт завершен",
                    "logo_30x30": "",
                    "description": f"Имя архива: {box_mac}_autogz.frk<br>Размер: {size}byte"
                }
            ]
        }

        return json.dumps(resp, ensure_ascii=False), 200, {
            'Content-Type': 'application/json; charset=utf-8',
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET, OPTIONS, POST',
            'Access-Control-Allow-Headers': 'Content-Type'
        }
    elif do == 'grid':
        # Формируем ответ для grid
        plrek = [
            {
                "title": "История игрушек 5",
                "logo_30x30": "http://fxmlparsers.in.net/VilkaDB/?wimg=http%3A%2F%2Fimage.tmdb.org%2Ft%2Fp%2Fw200%2F84igQj0DU3TgPrtQ7bHXHCio1sV.jpg",
                "playlist_url": "http://fxmlparsers.in.net/VilkaDB/?id=tmdb&tid=1084244&media_type=movie",
                "template": "<div style=\"width:113px;height:207px;text-align:left;margin:3px 6px;font-size: 17px;line-height: 17px;overflow: hidden;\"><div style=\"position: absolute;text-align: left;margin-left: -6px;width: 108px;overflow: hidden;text-overflow: ellipsis;\">$description</div><img src=\"$logo_30x30\" style=\"height:170px;width:113px;\"><div style=\"max-height: 34px;overflow: hidden;\">  $title</div> </div>",
                "sourse": "grid"
            },
            {
                "title": "Дом Дракона",
                "logo_30x30": "http://fxmlparsers.in.net/VilkaDB/?wimg=http%3A%2F%2Fimage.tmdb.org%2Ft%2Fp%2Fw200%2FhXyYN6LFo7QnKUA3QBx7B3KsnJE.jpg",
                "playlist_url": "http://fxmlparsers.in.net/VilkaDB/?id=tmdb&tid=94997&media_type=tv",
                "template": "<div style=\"width:113px;height:207px;text-align:left;margin:3px 6px;font-size: 17px;line-height: 17px;overflow: hidden;\"><div style=\"position: absolute;text-align: left;margin-left: -6px;width: 108px;overflow: hidden;text-overflow: ellipsis;\">$description</div><img src=\"$logo_30x30\" style=\"height:170px;width:113px;\"><div style=\"max-height: 34px;overflow: hidden;\">  $title</div> </div>",
                "sourse": "grid"
            },
            {
                "title": "Уидоус-Бэй",
                "logo_30x30": "http://fxmlparsers.in.net/VilkaDB/?wimg=http%3A%2F%2Fimage.tmdb.org%2Ft%2Fp%2Fw200%2F7Dc2FNMcOeNO61W2rOKgJDoVJ63.jpg",
                "playlist_url": "http://fxmlparsers.in.net/VilkaDB/?id=tmdb&tid=270476&media_type=tv",
                "template": "<div style=\"width:113px;height:207px;text-align:left;margin:3px 6px;font-size: 17px;line-height: 17px;overflow: hidden;\"><div style=\"position: absolute;text-align: left;margin-left: -6px;width: 108px;overflow: hidden;text-overflow: ellipsis;\">$description</div><img src=\"$logo_30x30\" style=\"height:170px;width:113px;\"><div style=\"max-height: 34px;overflow: hidden;\">  $title</div> </div>",
                "sourse": "grid"
            },
            {
                "title": "Обсессия",
                "logo_30x30": "http://fxmlparsers.in.net/VilkaDB/?wimg=http%3A%2F%2Fimage.tmdb.org%2Ft%2Fp%2Fw200%2FcdRHtfzxbpjxD5yOyFrRummb0yO.jpg",
                "playlist_url": "http://fxmlparsers.in.net/VilkaDB/?id=tmdb&tid=1339713&media_type=movie",
                "template": "<div style=\"width:113px;height:207px;text-align:left;margin:3px 6px;font-size: 17px;line-height: 17px;overflow: hidden;\"><div style=\"position: absolute;text-align: left;margin-left: -6px;width: 108px;overflow: hidden;text-overflow: ellipsis;\">$description</div><img src=\"$logo_30x30\" style=\"height:170px;width:113px;\"><div style=\"max-height: 34px;overflow: hidden;\">  $title</div> </div>",
                "sourse": "grid"
            },
            {
                "title": "Твоя вина: Лондон",
                "logo_30x30": "http://fxmlparsers.in.net/VilkaDB/?wimg=http%3A%2F%2Fimage.tmdb.org%2Ft%2Fp%2Fw200%2FkYWGLuLLnIYBvL2qCohhJGfRffU.jpg",
                "playlist_url": "http://fxmlparsers.in.net/VilkaDB/?id=tmdb&tid=1477317&media_type=movie",
                "template": "<div style=\"width:113px;height:207px;text-align:left;margin:3px 6px;font-size: 17px;line-height: 17px;overflow: hidden;\"><div style=\"position: absolute;text-align: left;margin-left: -6px;width: 108px;overflow: hidden;text-overflow: ellipsis;\">$description</div><img src=\"$logo_30x30\" style=\"height:170px;width:113px;\"><div style=\"max-height: 34px;overflow: hidden;\">  $title</div> </div>",
                "sourse": "grid"
            },
            {
                "title": "Я тебя отыщу",
                "logo_30x30": "http://fxmlparsers.in.net/VilkaDB/?wimg=http%3A%2F%2Fimage.tmdb.org%2Ft%2Fp%2Fw200%2FfPet94yeW8SXICnq423Kjes6VHs.jpg",
                "playlist_url": "http://fxmlparsers.in.net/VilkaDB/?id=tmdb&tid=278178&media_type=tv",
                "template": "<div style=\"width:113px;height:207px;text-align:left;margin:3px 6px;font-size: 17px;line-height: 17px;overflow: hidden;\"><div style=\"position: absolute;text-align: left;margin-left: -6px;width: 108px;overflow: hidden;text-overflow: ellipsis;\">$description</div><img src=\"$logo_30x30\" style=\"height:170px;width:113px;\"><div style=\"max-height: 34px;overflow: hidden;\">  $title</div> </div>",
                "sourse": "grid"
            },
            {
                "title": "Мандалорец и Грогу",
                "logo_30x30": "http://fxmlparsers.in.net/VilkaDB/?wimg=http%3A%2F%2Fimage.tmdb.org%2Ft%2Fp%2Fw200%2FyWPrjlrV9R0eXwBrCvbM95oiepd.jpg",
                "playlist_url": "http://fxmlparsers.in.net/VilkaDB/?id=tmdb&tid=1228710&media_type=movie",
                "template": "<div style=\"width:113px;height:207px;text-align:left;margin:3px 6px;font-size: 17px;line-height: 17px;overflow: hidden;\"><div style=\"position: absolute;text-align: left;margin-left: -6px;width: 108px;overflow: hidden;text-overflow: ellipsis;\">$description</div><img src=\"$logo_30x30\" style=\"height:170px;width:113px;\"><div style=\"max-height: 34px;overflow: hidden;\">  $title</div> </div>",
                "sourse": "grid"
            },
            {
                "title": "Закулисье реальности",
                "logo_30x30": "http://fxmlparsers.in.net/VilkaDB/?wimg=http%3A%2F%2Fimage.tmdb.org%2Ft%2Fp%2Fw200%2Fu2ffTxTmlP5OXBfv4EYI1spMC9L.jpg",
                "playlist_url": "http://fxmlparsers.in.net/VilkaDB/?id=tmdb&tid=1083381&media_type=movie",
                "template": "<div style=\"width:113px;height:207px;text-align:left;margin:3px 6px;font-size: 17px;line-height: 17px;overflow: hidden;\"><div style=\"position: absolute;text-align: left;margin-left: -6px;width: 108px;overflow: hidden;text-overflow: ellipsis;\">$description</div><img src=\"$logo_30x30\" style=\"height:170px;width:113px;\"><div style=\"max-height: 34px;overflow: hidden;\">  $title</div> </div>",
                "sourse": "grid"
            },
            {
                "title": "Ван-Пис",
                "logo_30x30": "http://fxmlparsers.in.net/VilkaDB/?wimg=http%3A%2F%2Fimage.tmdb.org%2Ft%2Fp%2Fw200%2FosRT8GsND3PfhvevsS5DK9px0LI.jpg",
                "playlist_url": "http://fxmlparsers.in.net/VilkaDB/?id=tmdb&tid=37854&media_type=tv",
                "template": "<div style=\"width:113px;height:207px;text-align:left;margin:3px 6px;font-size: 17px;line-height: 17px;overflow: hidden;\"><div style=\"position: absolute;text-align: left;margin-left: -6px;width: 108px;overflow: hidden;text-overflow: ellipsis;\">$description</div><img src=\"$logo_30x30\" style=\"height:170px;width:113px;\"><div style=\"max-height: 34px;overflow: hidden;\">  $title</div> </div>",
                "sourse": "grid"
            },
            {
                "title": "Извне",
                "logo_30x30": "http://fxmlparsers.in.net/VilkaDB/?wimg=http%3A%2F%2Fimage.tmdb.org%2Ft%2Fp%2Fw200%2FdFJ8exnjJoEfTlHoR58L4OlTSEu.jpg",
                "playlist_url": "http://fxmlparsers.in.net/VilkaDB/?id=tmdb&tid=124364&media_type=tv",
                "template": "<div style=\"width:113px;height:207px;text-align:left;margin:3px 6px;font-size: 17px;line-height: 17px;overflow: hidden;\"><div style=\"position: absolute;text-align: left;margin-left: -6px;width: 108px;overflow: hidden;text-overflow: ellipsis;\">$description</div><img src=\"$logo_30x30\" style=\"height:170px;width:113px;\"><div style=\"max-height: 34px;overflow: hidden;\">  $title</div> </div>",
                "sourse": "grid"
            }
        ]
        
        # Формируем полный ответ
        response_data = {
            "plrek": plrek,
            "pltop": {},
            "pllast": [],
            "stlast": [],
            "vhist": []
        }
        
        return json.dumps(response_data, ensure_ascii=False), 200, {
            'Content-Type': 'application/json; charset=utf-8',
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type'
        }
    
    elif do == 'fimport':
        # Load persisted settings/bookmarks/cloudflare or create sensible defaults
        default_settings = {
            "zakladki.xml": "_FPzakladki_ / _FPRaznoe_",
            "zakladkiSerials.xml": "_FPzakladki_ / _FPSeriali_",
            "zakladkiFilms.xml": "_FPzakladki_ / _FPFilmi_",
            "zakladkiIPTV.xml": "_FPzakladki_ / IPTV",
            "browser": "",
            "JTVRegion": "2",
            "next": "1",
            "quality": "3",
            "passwordkey": "0000",
            "password": "",
            "recovery": "1",
            "player": "media",
            "fon": "d",
            "pr": "70",
            "color": "#EEEEEE",
            "remote": "0",
            "remoteip": "",
            "streamplayer": "media",
            "lang": "ru",
            "panel": "1",
            "Ph": "100",
            "Pw": "100",
            "vk_code": "",
            "vk_id": "",
            "vk_token": "",
            "fs": "1",
            "sortiptv": "0",
            "xmode": "0",
            "pip": "0",
            "audioplayer": "1",
            "ts": "0",
            "timeoutiptv": "35",
            "rate": "0",
            "country": "0",
            "ads": "",
            "livesearch": "",
            "weather": "",
            "serv": "",
            "sidebar": "0",
            "return": "",
            "adult": "0",
            "time": "0",
            "udp": "",
            "keyboard": "",
            "proxy": "",
            "third": "0",
            "scrsaver": "1",
            "name": username,
            "zoom": "100",
            "acestream": "",
            "font": "",
            "torrserve": "",
            "headers": "1",
            "torrserve2": "-1",
            "tile": "",
            "focus": "",
            "tileurl": "",
            "tileiconheight": "",
            "tiletitleheight": "",
            "profile_server": "",
            "idprotect": "0"
        }

        default_bookmarks = [
            {"url": "about:blank", "title": "_FPDobroPozhalovat_", "img": "", "s": 0}
        ]

        default_shortcuts = [
            {"url": "about:blank", "title": "_FPDobroPozhalovat_", "img": "none", "s": 7, "top": 0},
            {"url": "about:settings", "img": "none", "title": "_FPSettings_"}
        ]

        device_key = _device_key(box_mac)
        state = _load_device_state(device_key)

        stored = state.get('settings') or {}
        if not isinstance(stored, dict):
            stored = {}
        # Older builds merged the mt block into settings, so the real "country"
        # setting was overwritten by a geo code such as "RU". Drop such values.
        country_value = stored.get('country')
        if (isinstance(country_value, str) and len(country_value) == 2
                and country_value.isalpha() and country_value.isupper()):
            stored.pop('country', None)

        session = state.get('session') or {}
        if not isinstance(session, dict):
            session = {}
        # Legacy builds kept config/fav/search inside settings.json.
        for key in SESSION_KEYS:
            if key not in session and key in stored:
                session[key] = stored[key]

        # Complete flat settings: defaults plus whatever was actually saved.
        settings = dict(default_settings)
        settings.update({
            key: value for key, value in stored.items()
            if key not in SESSION_KEYS and key not in MT_KEYS
            and not _is_cloudflare_key(key)
        })
        # This portal is the storage backend: always tell the client to load
        # its data from the server (otherwise it never calls fimport on boot).
        settings['ts'] = '1'

        bookmarks = state.get('bookmarks')
        if bookmarks is None:
            bookmarks = default_bookmarks
        shortcuts = state.get('shortcuts')
        if not isinstance(shortcuts, list) or not shortcuts:
            shortcuts = default_shortcuts
        cloudflare = state.get('cloudflare') or {}
        if not isinstance(cloudflare, dict):
            cloudflare = {}
        cloudflare.setdefault('cloudflare.appfxml.com', {"gid": cookie_gid})

        # Generate MT block dynamically (not persisted)
        mt_number = random.randint(1000000000, 1999999999)
        mt_string = f"MT{mt_number}QR=E{random.randint(1000,9999)}"
        mt_data = {
            "mt": mt_string,
            "gid": cookie_gid,
            "tgid": None,
            "is_subscribed": None,
            "payd": 0,
            "err": "",
            "dom": "cloudflare.appinfo.su",
            "merr": "",
            "ip": request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0],
            "country": country,
            "city": "",
            "ex": "",
            "timestamp": int(time.time()),
            "referer": ""
        }
        
        # Build delimited response from persisted data (parts are positional,
        # the client expects exactly 38 segments).
        default_search = {"sites": [
            {"logo": "http://fxmlparsers.in.net/icons/play.png", "type": "site", "title": "VideoCDN.tv", "dop": 2, "url": "http://fxmlparsers.in.net/http://videocdn.tv/?id=search&search=%s"},
            {"logo": "http://parsers.appfxml.com/icons/rutube.png", "type": "site", "title": "Rutube", "dop": 1, "url": "http://parsers.appfxml.com/https://rutube.ru/?id=search&search=%s"},
            {"logo": "http://fxmlparsers.in.net/icons/rezka.png", "type": "site", "title": "Rezka", "dop": 1, "url": "http://fxmlparsers.in.net/http://rezka.ag/?id=search&search=%s"}
        ]}
        fav = session.get('fav')
        if not isinstance(fav, list):
            fav = []
        config_block = {
            "config": session.get('config') or {"ver": 3, "best": 0, "order": ["omnibox", "fav"]},
            "fav": fav,
            "search": session.get('search') or default_search,
        }

        profile = [{
            "xml_url": "http://cloudflare.appinfo.su/browseraccount/",
            "type": "", "model": "js", "time": 1774461580,
            "title": "Профиль", "icon": "http://appfxml.com/msx/fork2m.png"
        }]

        browser_profile = cloudflare.get('http://cloudflare.appinfo.su/browseraccount/')
        if not isinstance(browser_profile, dict):
            browser_profile = {
                "c": 6, "title": "Профиль",
                "logo_30x30": "http://appfxml.com/msx/fork2m.png",
                "tp": 1774461580, "parser": "", "local": ""
            }

        # Quick-enter history for a brand new box. Must not contain any
        # hardcoded addresses (an old template carried a foreign LAN IP here).
        sources = []

        # Start from the segments this box sent last time. This preserves
        # history, bookmarks, zakladki, search history and every other slot
        # that is not rebuilt below. A brand new box gets the default template.
        raw_segments = state.get('segments')
        parts = [''] * 38
        if isinstance(raw_segments, list):
            for index, value in enumerate(raw_segments[:38]):
                if isinstance(value, str):
                    parts[index] = value
        else:
            parts[2] = json.dumps(profile, ensure_ascii=False)
            parts[15] = json.dumps(sources, ensure_ascii=False)

        # Drop a foreign hardcoded address that an old template seeded into
        # the quick-enter history (segment 15). It is not user data; real
        # entries sent by the box itself are kept untouched. The address is
        # deployment-specific, so it comes from the environment instead of
        # being baked into the source: FORK_PLAYER_LEGACY_IP=http://<addr>.
        legacy_ip = os.environ.get('FORK_PLAYER_LEGACY_IP', '').rstrip('/')
        if legacy_ip:
            try:
                enteres = json.loads(parts[15])
                if isinstance(enteres, list):
                    cleaned = [entry for entry in enteres
                               if not (isinstance(entry, dict)
                                       and isinstance(entry.get('n'), str)
                                       and entry['n'].rstrip('/') == legacy_ip)]
                    if len(cleaned) != len(enteres):
                        parts[15] = json.dumps(cleaned, ensure_ascii=False)
            except Exception:
                pass

        parts[1] = json.dumps(config_block, ensure_ascii=False)
        parts[3] = json.dumps(settings, ensure_ascii=False)
        parts[5] = json.dumps(shortcuts, ensure_ascii=False)
        parts[24] = json.dumps(bookmarks, ensure_ascii=False)
        parts[31] = json.dumps(cloudflare, ensure_ascii=False)
        parts[32] = json.dumps(mt_data, ensure_ascii=False)
        parts[33] = json.dumps({'http://cloudflare.appinfo.su/browseraccount/': browser_profile}, ensure_ascii=False)
        full_response = '[-..-]'.join(parts)

        _log_request('fimport', device_key, {
            'from': request.headers.get('X-Forwarded-For', request.remote_addr).split(',')[0],
            'mode': request.args.get('v') or '',
            'jsv': request.args.get('jsv') or '',
            'platform': platform,
            'name': settings.get('name'),
            'quality': settings.get('quality'),
            'fon': settings.get('fon'),
            'settings_count': len(settings),
            'has_segments': isinstance(raw_segments, list),
        })
        return full_response, 200, {
            'Content-Type': 'text/html; charset=UTF-8',
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type'
        }
    
    else:
        return json.dumps({"error": f"Unknown do parameter: {do}"}), 400, {
            'Content-Type': 'application/json; charset=utf-8',
            'Access-Control-Allow-Origin': '*'
        }
    
if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)
