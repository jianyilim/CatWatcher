#!/usr/bin/env python3
"""Cat Watch agent: looks for a cat on ONE camera on YOUR network, entirely on your own computer.
Live mode watches the camera now. History mode (TP-Link VIGI) searches past recordings between two times.
Nothing is uploaded. Snapshots are saved for YOU to look at; you decide whether to share them."""
import argparse, asyncio, datetime, hashlib, json, os, platform, re, ssl, subprocess, sys, time
import numpy as np
from PIL import Image, ImageDraw

def log(out, *a):
    line = datetime.datetime.now().strftime('%d/%m %H:%M:%S ') + ' '.join(str(x) for x in a)
    print(line, flush=True)
    with open(os.path.join(out, 'agent.log'), 'a', encoding='utf8') as f: f.write(line + '\n')

def notify(title, msg):
    if os.environ.get('CATWATCH_QUIET'): return   # tests and background checks stay silent
    try:
        s = platform.system()
        if s == 'Darwin':
            subprocess.run(['osascript', '-e', f'display notification "{msg}" with title "{title}" sound name "Glass"'], capture_output=True)
        elif s == 'Windows':
            ps = ("[reflection.assembly]::loadwithpartialname('System.Windows.Forms')|Out-Null;"
                  "$n=New-Object System.Windows.Forms.NotifyIcon;$n.Icon=[System.Drawing.SystemIcons]::Information;"
                  f"$n.Visible=$true;$n.ShowBalloonTip(8000,'{title}','{msg}',[System.Windows.Forms.ToolTipIcon]::Info);Start-Sleep 9;$n.Dispose()")
            subprocess.Popen(['powershell', '-NoProfile', '-Command', ps])
        else:
            subprocess.run(['notify-send', title, msg], capture_output=True)
    except Exception:
        pass

def device_name():
    try:
        import torch
        if torch.cuda.is_available(): return 'cuda'
        if torch.backends.mps.is_available(): return 'mps'
    except Exception:
        pass
    return 'cpu'

def pick_model(name):
    if name != 'auto': return name
    return 'yolo11x.pt' if device_name() in ('cuda', 'mps') else 'yolo11m.pt'

def write_json(path, obj):
    """Writes a whole file at once. Windows refuses to replace a file another program is reading, so retry briefly."""
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w', encoding='utf8') as f: json.dump(obj, f)
    for i in range(20):
        try: os.replace(tmp, path); return
        except PermissionError:
            if i == 19: raise
            time.sleep(0.05)

def plural(n, word): return f'{n} {word}' + ('' if n == 1 else 's')

def safe_name(n, fallback='camera'):
    return re.sub(r'[^A-Za-z0-9_-]+', '-', n).strip('-') or fallback

CHILDREN = []
def _close_children(*_):
    for c in CHILDREN:
        try:
            if c.poll() is None: c.kill()
        except Exception: pass
import atexit, signal
atexit.register(_close_children)
try: signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))   # stopping runs the clean-up above
except Exception: pass

def live_frames(source, fps, w, h):
    """Live camera video read inside this process. On a Mac, a background service may not let a separate
    ffmpeg program reach the home network (Local Network privacy), but this process is allowed."""
    os.environ.setdefault('OPENCV_FFMPEG_CAPTURE_OPTIONS', 'rtsp_transport;tcp')
    import cv2
    cap = cv2.VideoCapture(source, cv2.CAP_FFMPEG)
    if not cap.isOpened():
        print('video reader: could not open the camera stream', flush=True); return
    step, nxt = 1.0 / fps, 0.0
    try:
        while True:
            if not cap.grab(): break
            now = time.time()
            if now < nxt: continue
            nxt = now + step
            ok, fr = cap.retrieve()
            if not ok: break
            yield np.ascontiguousarray(cv2.resize(fr, (w, h))[:, :, ::-1])
    finally:
        cap.release()

def frames(source, fps, w=1280, h=720, seek=0):
    if source.lower().startswith('rtsp'):
        yield from live_frames(source, fps, w, h); return
    cmd = ['ffmpeg', '-v', 'error']
    if source.lower().startswith('rtsp'): cmd += ['-rtsp_transport', 'tcp']
    if seek > 0: cmd += ['-ss', f'{seek:.3f}']
    cmd += ['-i', source, '-vf', f'fps={fps},scale={w}:{h}', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-']
    import tempfile
    errf = tempfile.TemporaryFile()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf); CHILDREN.append(p)
    n = w * h * 3; got = 0
    try:
        while True:
            b = p.stdout.read(n)
            if len(b) < n: break
            got += 1
            yield np.frombuffer(b, np.uint8).reshape(h, w, 3)
    finally:
        p.kill()
        if got == 0:                                   # say why, without the password
            try:
                errf.seek(0); msg = errf.read()[-400:].decode('utf8', 'ignore').strip().replace('\n', ' | ')
                msg = re.sub(r'//[^@/]*@', '//***@', msg)
                if msg: print('video reader:', msg[-300:], flush=True)
            except Exception: pass
        errf.close()

class Detector:
    """Two kinds of result:
    - Cat: the cat/dog detector (YOLO) is confident.
    - Movement: a small, animal-sized thing moves and stays in view for a few frames while no person or bird is seen.
      This catches cats the detector cannot recognise, e.g. half hidden behind a car. Saved separately, to check by eye."""
    def __init__(self, model, dev, out, name, conf=0.30, cooldown=600, always_check=20, live=True, movement=True):
        self.m, self.dev, self.out, self.name = model, dev, out, name
        self.conf, self.cooldown, self.always, self.live, self.movement = conf, cooldown, always_check, live, movement
        self.last_alert = -1e12; self.hits = []; self.found = 0; self.moves = 0; self.mv_spots = []
        self.reset()
    def new_pass(self):
        """Before checking footage again from an earlier time (e.g. the full check after a quick pass)."""
        self.last_alert = -1e12; self.hits = []; self.mv_spots = []; self.last_mv = -1e12
        self.reset()
    def reset(self):
        self.prev = None; self.active_until = -1e12; self.last_check = -1e12
        self.mbg = None; self.tracks = []; self.block_until = -1e12
    def _movement(self, fr, t):
        import cv2
        g = cv2.resize(cv2.cvtColor(fr, cv2.COLOR_RGB2GRAY), (320, 180), interpolation=cv2.INTER_AREA).astype(np.float32)
        if self.mbg is None: self.mbg = g.copy(); return None
        light = abs(float(g.mean()) - float(self.mbg.mean()))
        mask = (cv2.absdiff(g, self.mbg) > 22).astype(np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        cv2.accumulateWeighted(g, self.mbg, 0.05)
        if mask.mean() > 0.15 or light > 4: self.tracks = []; return None   # light change, dawn/dusk or camera switching day/night
        n, lab, stats, cent = cv2.connectedComponentsWithStats(mask, 8)
        cands = [(cent[i], stats[i]) for i in range(1, n) if 30 <= stats[i][4] <= 1200 and stats[i][2] <= 90 and stats[i][3] <= 90]
        for (cx, cy), s in cands:
            tr = next((tr for tr in self.tracks if abs(tr['x'] - cx) < 25 and abs(tr['y'] - cy) < 25), None)
            if tr: tr.update(x=cx, y=cy, hits=tr['hits'] + 1, last=t, box=s)
            else: self.tracks.append({'x': cx, 'y': cy, 'hits': 1, 'first': t, 'last': t, 'box': s})
        self.tracks = [tr for tr in self.tracks if t - tr['last'] <= 6]
        best = max((tr for tr in self.tracks if tr['hits'] >= 5), key=lambda tr: tr['hits'], default=None)
        if best is None: return None
        x, y, w, h = [int(v) for v in best['box'][:4]]
        return (x * 4, y * 4, (x + w) * 4, (y + h) * 4), (best['x'], best['y'])
    def feed(self, fr, t):
        g = np.asarray(Image.fromarray(fr).convert('L').resize((160, 90)), dtype=np.int16)
        moving = self.prev is not None and (np.abs(g - self.prev) > 25).mean() > 0.004
        self.prev = g if self.prev is None else (0.9 * self.prev + 0.1 * g).astype(np.int16)
        mv = self._movement(fr, t) if self.movement else None
        if moving or mv: self.active_until = t + 6
        if not (t < self.active_until or t - self.last_check >= self.always): return
        self.last_check = t
        r = self.m.predict(fr, conf=0.25, imgsz=1280, classes=[0, 14, 15, 16], verbose=False, device=self.dev)[0]
        people = [tuple(float(v) for v in b.xyxy[0].tolist()) for b in r.boxes if int(b.cls[0]) == 0 and float(b.conf[0]) >= 0.3]
        def on_person(b):                         # a crouching person is often mistaken for a cat or dog
            x1, y1, x2, y2 = (float(v) for v in b.xyxy[0].tolist()); area = max(1.0, (x2 - x1) * (y2 - y1))
            for px1, py1, px2, py2 in people:
                iw = max(0.0, min(x2, px2) - max(x1, px1)); ih = max(0.0, min(y2, py2) - max(y1, py1))
                if iw * ih / area >= 0.5: return True
            return False
        cats = [b for b in r.boxes if int(b.cls[0]) in (15, 16) and not on_person(b)]
        if any(int(b.cls[0]) in (0, 14) and float(b.conf[0]) >= 0.35 for b in r.boxes): self.block_until = t + 8   # a person or bird is here
        saved = False
        if cats:
            b = max(cats, key=lambda x: float(x.conf[0]))
            c = float(b.conf[0]); box = tuple(int(v) for v in b.xyxy[0].tolist()); kind = 'cat' if int(b.cls[0]) == 15 else 'dog'
            self.hits = [(tt, cc) for tt, cc in self.hits if 0 <= t - tt < 12] + [(t, c)]
            strong = c >= 0.5 or sum(1 for _, cc in self.hits if cc >= self.conf) >= 2
            if strong and t - self.last_alert >= self.cooldown:
                self.last_alert = t; self.save(fr, box, c, t, kind=kind); saved = True
            if strong: saved = True
        if mv and not saved and t >= self.block_until and t - getattr(self, 'last_mv', -1e12) >= 300:   # at most one movement photo per 5 minutes
            box, (cx, cy) = mv
            self.mv_spots = [(sx, sy, st) for sx, sy, st in self.mv_spots if t - st < 600]
            if not any(abs(sx - cx) < 40 and abs(sy - cy) < 40 for sx, sy, st in self.mv_spots):   # one per spot per 10 minutes
                self.mv_spots.append((cx, cy, t)); self.last_mv = t; self.save(fr, box, 0.0, t, movement=True)
    def save(self, fr, box, c, t, movement=False, kind='cat'):
        when = datetime.datetime.fromtimestamp(t)
        d = os.path.join(self.out, when.strftime('%Y-%m-%d')); os.makedirs(d, exist_ok=True)
        im = Image.fromarray(fr); ImageDraw.Draw(im).rectangle(box, outline=(255, 196, 0) if movement else (255, 0, 0), width=4)
        x1, y1, x2, y2 = box; pad = 120 if movement else 90
        mode = getattr(self, 'mode_tag', None) or ('LIVE' if self.live else 'REC')
        mode += ('M' if movement else 'D' if kind == 'dog' else '')
        # do not save the same visit twice (e.g. when the same hours are searched again)
        # (a cat photo and a "dog or cat" photo of the same moment are the same visit)
        same = re.escape(mode) if movement else re.escape(mode.rstrip('D')) + 'D?'
        stamp_re = re.compile(re.escape(self.name) + r'_' + same + r'_(\d{4}-\d{2}-\d{2}_\d{6})_[\d.]+\.jpg$')
        for f in os.listdir(d):
            mm = stamp_re.match(f)
            if mm and abs(time.mktime(time.strptime(mm.group(1), '%Y-%m-%d_%H%M%S')) - t) < 60:
                return
        p1 = os.path.join(d, f'{self.name}_{mode}_{when.strftime("%Y-%m-%d_%H%M%S")}_{c:.2f}.jpg'); im.save(p1, quality=90)
        im.crop((max(0, x1 - pad), max(0, y1 - pad), min(im.width, x2 + pad), min(im.height, y2 + pad))).save(p1.replace('.jpg', '_crop.jpg'), quality=92)
        if movement:
            self.moves += 1
            log(self.out, 'movement', when.strftime('%d/%m %H:%M:%S'), p1)
            if getattr(self, 'on_move', None): self.on_move(when)
            return
        self.found += 1
        if getattr(self, 'on_found', None): self.on_found(when, c, kind)
        log(self.out, 'possible cat/dog', when.strftime('%d/%m %H:%M:%S'), f'conf={c:.2f}', p1)
        if self.live: notify('Cat Watch', f'Possible cat on {self.name} - open Cat Watch to check')


TESLA_RE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})-(front|back|left_repeater|right_repeater|left_pillar|right_pillar|left|right)\.mp4$", re.I)
def tesla_clip(path):
    """Tesla dashcam / Sentry clip: (start time, camera) from its name, else None."""
    m = TESLA_RE.search(os.path.basename(path))
    if not m: return None
    return time.mktime(time.strptime(''.join(m.groups()[:6]), '%Y%m%d%H%M%S')), m.group(7).lower()

def file_start_time(path):
    """When a downloaded clip was recorded: from the file's own metadata, then its name, then its date on disk."""
    t = tesla_clip(path)
    if t: return t[0], 'from the Tesla file name'
    try:
        r = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format_tags=creation_time', '-of', 'csv=p=0', path], capture_output=True, text=True, timeout=20)
        v = r.stdout.strip()
        if v and not v.startswith('1970'):
            return datetime.datetime.fromisoformat(v.replace('Z', '+00:00')).timestamp(), 'from the file'
    except Exception:
        pass
    m = re.search(r'(20\d{2})[-_]?(\d{2})[-_]?(\d{2})[-_ T]?(\d{2})[-_:]?(\d{2})[-_:]?(\d{2})', os.path.basename(path))
    if m:
        try: return time.mktime(time.strptime(''.join(m.groups()), '%Y%m%d%H%M%S')), 'from the file name'
        except Exception: pass
    return os.path.getmtime(path), 'from the file date (may be off)'

def video_size(path, width=1280):
    """Frame size keeping the video's own shape (Tesla cameras are not 16:9)."""
    try:
        w, h = [int(v) for v in subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=width,height', '-of', 'csv=p=0', path], capture_output=True, text=True, timeout=20).stdout.split(',')[:2]]
        return width, int(round(width * h / w / 2)) * 2
    except Exception:
        return 1280, 720

def check_file(path, base, det, step=2.0, progress=None, stop_at=None, start_at=None, size=(1280, 720)):
    """Checks an ordinary real-time video: one frame every `step` seconds, timed from `base`. Returns seconds covered."""
    det.reset(); k = 0
    skip = max(0.0, (start_at or 0) - base)    # jump straight to the search window instead of decoding up to it
    base += skip
    for k, fr in enumerate(frames(path, 1.0 / step, w=size[0], h=size[1], seek=skip)):
        t = base + k * step
        if stop_at and t > stop_at: break
        det.feed(fr, t)
        if progress and k % 20 == 0: progress(t)
    return k * step

def tapo_recordings(cfg, frm, to):
    """Lists recordings on a Tapo camera's memory card between frm and to (unofficial pytapo library)."""
    from pytapo import Tapo
    tapo = Tapo(cfg['ip'], cfg.get('user', 'admin'), cfg['pw'], cfg.get('cloud_pw', ''))
    tc = tapo.getTimeCorrection() or 0            # camera clock -> real time
    items = []; day = datetime.date.fromtimestamp(frm)
    while day <= datetime.date.fromtimestamp(to):
        for rec in (tapo.getRecordings(day.strftime('%Y%m%d')) or []):
            for v in rec.values():
                s, e = int(v['startTime']), int(v['endTime'])
                if e + tc >= frm and s + tc <= to: items.append((s, e))
        day += datetime.timedelta(days=1)
    return tapo, tc, sorted(set(items))

def tapo_download(tapo, s, e, tc, folder):
    from pytapo.media_stream.downloader import Downloader
    name = f'tapo_{s}.mp4'
    status = asyncio.run(Downloader(tapo, s, e, tc, folder + '/', None, True, None, name).downloadFile())
    p = os.path.join(folder, name)
    return p if os.path.exists(p) else None

# ---------- TP-Link VIGI recorded-video playback (same method used to search our own cameras) ----------
def vigi_stream(ip, user, pw, start, wall, sink, scale='4/1', client_id=17, event_filter=0, info=None):
    """Streams recorded video starting at `start` (epoch) for `wall` seconds into sink(bytes). Returns (bytes, last_error_code).
    event_filter=1 plays only the moments the camera marked as motion, skipping everything in between.
    info['finished'] is set when the camera says there is nothing more to play (for that day)."""
    import urllib.parse as up, websockets
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    md5 = lambda s: hashlib.md5(s.encode()).hexdigest()
    def auth(ch):
        p = hashlib.sha256(pw.encode()).hexdigest().upper(); nc = '00000001'; cn = os.urandom(8).hex()
        a1 = md5(f"{user}:{ch['realm']}:{p}"); a2 = md5('GET:/stream')
        return {'username': user, 'realm': ch['realm'], 'nonce': ch['nonce'], 'uri': '/stream', 'algorithm': ch['algorithm'],
                'response': md5(f"{a1}:{ch['nonce']}:{nc}:{cn}:{ch['qop']}:{a2}"), 'opaque': ch['opaque'], 'qop': ch['qop'], 'nc': nc, 'cnonce': cn}
    def mp(obj):
        j = json.dumps(obj, separators=(',', ':'))
        return '----client-stream-boundary--\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s\r\n' % (len(j), j)
    async def run():
        hdr = {'Content-Type': 'multipart/mixed;boundary=--client-stream-boundary--', 'X-SECURE-HASH-1': ''}
        sp = up.quote(json.dumps(hdr, separators=(',', ':')), safe="!'()*-._~")
        nb = 0; err = None
        async with websockets.connect(f'wss://{ip}:8443/stream', ssl=ctx, subprotocols=[sp], max_size=None, open_timeout=15) as ws:
            m = json.loads(await ws.recv())
            await ws.send(json.dumps({'type': 'request', 'seq': 0, 'params': {'method': 'do', 'authenticate': auth(m['params'])}}))
            await ws.send(mp({'type': 'request', 'seq': 0, 'params': {'method': 'get', 'playback': {'client_id': client_id, 'scale': scale, 'channels': [0],
                              'event_type': [1], 'event_filter': event_filter, 'start_time': str(int(start))}}}))
            t0 = time.time()
            while time.time() - t0 < wall:
                try: m = await asyncio.wait_for(ws.recv(), 10)
                except Exception: break
                if isinstance(m, bytes):
                    i = m.find(b'\r\n\r\n'); hd = m[:i]
                    if b'video/mp2t' in hd: sink(m[i + 4:]); nb += len(m) - i - 4
                    elif b'application/json' in hd:
                        mm = re.search(rb'"error_code":\s*(-?\d+)', m[i + 4:])
                        if mm: err = int(mm.group(1))
                        if b'"finished"' in m[i + 4:]:
                            if info is not None: info['finished'] = True
                            break
                else:
                    mm = re.search(r'"error_code":\s*(-?\d+)', m)
                    if mm: err = int(mm.group(1))
                    if '"finished"' in m:
                        if info is not None: info['finished'] = True
                        break
        return nb, err
    try:
        return asyncio.run(run())
    except Exception as ex:
        return 0, repr(ex)[:80]

def vigi_chunk(ip, user, pw, start, wall, out_ts, scale='4/1', client_id=17):
    with open(out_ts, 'wb') as fo:
        return vigi_stream(ip, user, pw, start, wall, fo.write, scale, client_id)


class Progress:
    def __init__(self, path, det, frm, to):
        import threading
        self.path, self.det, self.lock = path, det, threading.Lock()
        if not os.path.exists(path): write_json(path, {'status': 'running', 'from': frm, 'to': to, 'pos': frm, 'found': 0, 'activity': []})
        self.fmt = lambda t: datetime.datetime.fromtimestamp(t).strftime('%a %d %b %H:%M')
        det.on_found = lambda when, c, kind='cat': self.act(f'Possible {"cat" if kind == "cat" else "dog or cat"} at {when.strftime("%a %d %b %H:%M:%S")} ({int(c * 100)}%)')
        det.on_move = lambda when: self.act(f'Movement at {when.strftime("%a %d %b %H:%M:%S")} - check the photo')
    def P(self, **k):
        with self.lock:
            try: s = json.load(open(self.path))
            except Exception: s = {}
            s.update(k); s['found'] = self.det.found; s['moves'] = self.det.moves; write_json(self.path, s)
    def act(self, text):
        with self.lock:
            try: acts = json.load(open(self.path)).get('activity', [])
            except Exception: acts = []
        self.P(activity=(acts + [[time.time(), text]])[-40:])

def files_mode(a, det):
    """Checks video files someone downloaded (any camera brand)."""
    files = [f for f in a.files if os.path.exists(f)]
    starts = [file_start_time(f) for f in files]
    if a.starts:
        starts = [((float(x), 'set by you') if x not in ('', 'auto') else st) for x, st in zip(a.starts, starts)]
    frm = min(s for s, _ in starts) if starts else time.time()
    durs = [float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', f], capture_output=True, text=True).stdout.strip() or 0) for f in files]
    to = max((s + d for (s, _), d in zip(starts, durs)), default=frm)
    pr = Progress(os.path.join(a.out, f'search_{a.cam or "files"}.json'), det, frm, to)
    pr.P(started=time.time(), **{'from': frm, 'to': to})
    total = sum(durs) or 1; done = 0; started = time.time(); base_name = det.name
    for f, (s, how), d in zip(files, starts, durs):
        before = det.found; mv0 = det.moves
        tes = tesla_clip(f)
        if tes:                                   # a moving car: everything moves, so only the cat detector is used
            det.name = safe_name('Tesla ' + tes[1].replace('_', ' '), 'Tesla'); det.movement = False; step = 0.5
        else:
            det.name = base_name; det.movement = True; step = 1.0
        pr.P(msg=f'Checking {os.path.basename(f)} (starts {pr.fmt(s)}, time {how})')
        def prog(t, done=done):
            el = time.time() - started; cov = max(1, done + (t - s))
            pr.P(pos=t, eta=max(0, (total - cov) * el / cov))
        check_file(f, s, det, step=step, progress=prog, size=video_size(f) if tes else (1280, 720))
        done += d; new = det.found - before
        pr.act(f'Checked {os.path.basename(f)} ({pr.fmt(s)} - {pr.fmt(s + d)}, time {how}): ' + (plural(new, 'possible cat') if new else 'no cats') + (f', {plural(det.moves - mv0, "movement")}' if det.moves - mv0 else ''))
    pr.P(status='done', pos=to, msg='Finished', finished=time.time(), eta=0)
    pr.act(f'Finished: {plural(det.found, "possible cat photo")} found in {plural(len(files), "file")}')
    notify('Cat Watch', f'Video files checked: {plural(det.found, "possible cat photo")}')

def tapo_quick_pass(a, det, tapo, tc, items, pr, folder, only=False):
    """Tapo cameras keep a list of motion events: download just those moments and check them first.
    Returns the parts already checked, so the full check skips them. Empty when the camera has no event list."""
    try:
        evs, day = [], a.frm
        while day < a.to:                                # one day at a time: the camera answers up to 1000 events per question
            q = min(a.to, day + 86400)
            evs += [(float(x['start_time']), float(x['end_time'])) for x in (tapo.getEvents(int(day - tc), int(q - tc)) or [])]
            day = q
        win = event_windows(evs, [(s + tc, e + tc) for s, e in items], a.frm, a.to, most=None if only else 0.8)
    except Exception as ex:
        pr.act(('The camera did not give its motion events. Use a full search instead: ' if only else
                'The camera did not give its motion events, so all the footage is checked: ') + repr(ex)[:80]); return []
    if not win: return []
    pr.act(f'Quick pass: the camera marked {plural(len(win), "motion event")} ({round(sum(e - s for s, e in win) / 60)} min of video). Checking those first')
    before = det.found; done = []
    for n, (ws, we) in enumerate(win, 1):
        pr.P(msg=f'Quick pass: motion event {n} of {len(win)} ({pr.fmt(ws)})')
        try: path = tapo_download(tapo, int(ws - tc), int(we - tc), tc, folder)
        except Exception: path = None
        if not path: continue                            # the full check covers it
        try:
            check_file(path, ws, det, step=1.0, stop_at=we - 0.01)
            done.append((ws, we))
        finally:
            try: os.remove(path)
            except Exception: pass
    det.new_pass()
    new = det.found - before
    pr.act(f'Quick pass done: {plural(new, "possible cat")} in the motion events' + ('' if only else '. Now checking all the other footage'))
    if new and not only: notify('Cat Watch', f'Quick pass found {plural(new, "possible cat photo")}. Still checking the rest')
    return merge_spans(done)

def tapo_history(a, det, cfg):
    """Searches a Tapo camera's memory card: lists its recordings, downloads each one locally and checks it."""
    pr = Progress(os.path.join(a.out, f'search_{a.cam or "default"}.json'), det, a.frm, a.to)
    pr.P(started=time.time(), msg='Asking the Tapo camera for its list of recordings...')
    try:
        tapo, tc, items = tapo_recordings(cfg, a.frm, a.to)
    except Exception as ex:
        pr.act('Could not read the Tapo recordings: ' + repr(ex)[:150])
        pr.P(status='error', msg='Could not read the Tapo recordings. Check the Tapo account password and that the memory card has recordings.')
        return
    pr.act(f'The camera has {plural(len(items), "recording")} in this period')
    folder = os.path.join(a.out, '_tapo'); os.makedirs(folder, exist_ok=True)
    if getattr(a, 'events_only', False): pr.P(events_only=True)
    win = tapo_quick_pass(a, det, tapo, tc, items, pr, folder, only=bool(getattr(a, 'events_only', False)))
    if getattr(a, 'events_only', False):
        if not win: pr.act('The camera gave no motion events here. Use a full search to check this footage')
        pr.P(status='done', pos=a.to, msg='Finished (motion moments only)', finished=time.time(), eta=0)
        pr.act(f'Finished: {plural(det.found, "possible cat photo")} found. Footage without motion was not checked')
        notify('Cat Watch', f'Quick check finished: {plural(det.found, "possible cat photo")}')
        return
    started = time.time()
    for n, (s, e) in enumerate(items, 1):
        rs = s + tc
        parts = minus((max(rs, a.frm), min(e + tc, a.to)), win)
        pr.P(msg=f'Downloading recording {n} of {len(items)} ({pr.fmt(rs)})', pos=max(a.frm, rs))
        before = det.found
        if not parts:
            pr.act(f'Checked {pr.fmt(rs)} - {pr.fmt(e + tc)}: all of it in the quick pass'); continue
        try:
            path = tapo_download(tapo, s, e, tc, folder)
        except Exception as ex:
            pr.act(f'Could not download the recording at {pr.fmt(rs)}: ' + repr(ex)[:100]); gap_at(pr, rs); continue
        if not path: pr.act(f'Recording at {pr.fmt(rs)} is still being written, skipped'); gap_at(pr, rs); continue
        pr.P(msg=f'Checking recording {n} of {len(items)} ({pr.fmt(rs)})')
        end = min(e + tc, a.to)
        for ps, pe in parts:
            check_file(path, rs, det, step=1.0, stop_at=pe if pe >= end else pe - 0.01, progress=lambda t: pr.P(pos=t), start_at=ps)
        try: os.remove(path)
        except Exception: pass
        el = time.time() - started; cov = max(1, (e + tc) - a.frm)
        pr.P(pos=min(e + tc, a.to), eta=max(0, (a.to - (e + tc)) * el / cov))
        pr.act(f'Checked {pr.fmt(rs)} - {pr.fmt(e + tc)}: ' + (plural(det.found - before, 'possible cat') if det.found - before else 'no cats'))
    pr.P(status='done', pos=a.to, msg='Finished', finished=time.time(), eta=0)
    pr.act(f'Finished: {plural(det.found, "possible cat photo")} found')
    notify('Cat Watch', f'Search finished: {plural(det.found, "possible cat photo")}')


# ---------- Hikvision cameras and recorders (ISAPI, Hikvision's published interface) ----------
def _hik_offset(cfg, auth):
    """The camera's UTC offset in seconds, from its own clock settings, or None if it does not say."""
    import requests
    try:
        r = requests.get(_hik_base(cfg) + '/ISAPI/System/time', auth=auth, timeout=10)
        m = re.search(r'<localTime>[^<]*?(Z|[+-]\d{2}:?\d{2})\s*</localTime>', r.text)
        if r.ok and m:
            z = m.group(1)
            if z == 'Z': return 0
            sign = -1 if z[0] == '-' else 1; hh, mm = int(z[1:3]), int(z[-2:])
            return sign * (hh * 3600 + mm * 60)
    except Exception:
        pass
    return None
def _hik_base(cfg): return (cfg.get('isapi') or f"http://{cfg['ip']}").rstrip('/')
def _hik_channel(cfg):
    m = re.search(r'Channels/(\d+?)0[12]\b', cfg.get('source') or '')
    return int(cfg.get('channel') or (m.group(1) if m else 1))
def _hik_time(ts, off):
    """Hikvision search times are the camera's own wall clock, written with a "Z" (most firmware reads them that way)."""
    if off is None: return datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%dT%H:%M:%SZ')
    return datetime.datetime.utcfromtimestamp(ts + off).strftime('%Y-%m-%dT%H:%M:%SZ')
def _hik_parse(v, off):
    import calendar
    v = v.strip()
    m = re.match(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?([+-]\d{2}:?\d{2})?', v)
    naive = time.strptime(m.group(1), '%Y-%m-%dT%H:%M:%S')
    if m.group(2):                                # an explicit offset is unambiguous
        z = m.group(2); sign = -1 if z[0] == '-' else 1
        return calendar.timegm(naive) - sign * (int(z[1:3]) * 3600 + int(z[-2:]) * 60)
    if off is None: return time.mktime(naive)     # camera clock assumed to match this computer
    return calendar.timegm(naive) - off           # camera wall clock -> real time
CONTINUOUS = {'CMR', 'TIMING', 'CONTINUOUS', 'MANUAL', 'COMMAND', 'ALLRECORD', ''}
EVENT_KINDS = ('AllEvent', 'MOTION', 'VMD', 'ALARM', 'EDR', 'ALARMORMOTION', 'ALARMANDMOTION', 'SMART')

def _hik_search(cfg, frm, to, auth, off, kind=''):
    """One recording search. kind '' lists everything; otherwise only that record type (if the camera supports it).
    Returns (start, end, playbackURI, record type) for each recording."""
    import requests, uuid
    from xml.sax.saxutils import unescape
    track = f"{_hik_channel(cfg)}01"
    sid = str(uuid.uuid4()).upper()               # the same searchID for every page of one search
    desc = '//recordType.meta.std-cgi.com' + (f'/{kind}' if kind else '')
    items, seen, pos = [], set(), 0
    for _ in range(200):                          # at most 10,000 recordings; never loop forever
        body = ('<?xml version="1.0" encoding="utf-8"?><CMSearchDescription>'
                f'<searchID>{sid}</searchID><trackList><trackID>{track}</trackID></trackList>'
                f'<timeSpanList><timeSpan><startTime>{_hik_time(frm, off)}</startTime><endTime>{_hik_time(to, off)}</endTime></timeSpan></timeSpanList>'
                f'<maxResults>50</maxResults><searchResultPostion>{pos}</searchResultPostion>'
                f'<metadataList><metadataDescriptor>{desc}</metadataDescriptor></metadataList></CMSearchDescription>')
        r = requests.post(_hik_base(cfg) + '/ISAPI/ContentMgmt/search', data=body.encode(), auth=auth, timeout=30,
                          headers={'Content-Type': 'application/xml'})
        if r.status_code == 401: raise RuntimeError('the camera refused the username or password')
        r.raise_for_status()
        txt = r.text
        found = re.findall(r'<searchMatchItem>(.*?)</searchMatchItem>', txt, re.S)
        new = 0
        for it in found:
            s = re.search(r'<startTime>([^<]+)</startTime>', it); e = re.search(r'<endTime>([^<]+)</endTime>', it)
            u = re.search(r'<playbackURI>([^<]+)</playbackURI>', it)
            k = re.search(r'recordType\.meta\.std-cgi\.com/(\w+)', it)
            if s and e and u:
                key = (_hik_parse(s.group(1), off), _hik_parse(e.group(1), off), unescape(u.group(1)))
                if key not in seen: seen.add(key); items.append(key + (k.group(1) if k else '',)); new += 1
        pos += len(found)
        if 'MORE' not in txt or not new: break
    return sorted(items)

def _hik_auth(cfg):
    from requests.auth import HTTPDigestAuth
    auth = HTTPDigestAuth(cfg.get('user', 'admin'), cfg['pw'])
    return auth, _hik_offset(cfg, auth)

def hik_segments(cfg, frm, to):
    """All recordings for one channel between frm and to: (start, end, playbackURI, record type)."""
    auth, off = _hik_auth(cfg)
    return _hik_search(cfg, frm, to, auth, off)

def hik_recordings(cfg, frm, to):
    """Lists recorded segments (start, end, playbackURI) for one channel between frm and to."""
    return [x[:3] for x in hik_segments(cfg, frm, to)]

def merge_spans(spans, pad=0.0, lo=None, hi=None):
    """Joins overlapping (start, end) times, widened by pad seconds and kept inside lo..hi."""
    out = []
    for s, e in sorted((s - pad, e + pad) for s, e in spans):
        if lo is not None: s = max(s, lo)
        if hi is not None: e = min(e, hi)
        if e <= s: continue
        if out and s <= out[-1][1]: out[-1][1] = max(out[-1][1], e)
        else: out.append([s, e])
    return [tuple(x) for x in out]

def hik_events(cfg, frm, to, segs):
    """Times the camera marked as an event (motion, alarm, line crossing...). Empty when it only records continuously,
    or when it ignores the event filter, so the caller then simply checks everything."""
    ev = [(s, e) for s, e, _, k in segs if k.upper() not in CONTINUOUS]
    whole = {(s, e) for s, e, _, _ in segs}
    try: auth, off = _hik_auth(cfg)
    except Exception: return []
    for kind in EVENT_KINDS:
        try: got = _hik_search(cfg, frm, to, auth, off, kind)
        except Exception: continue
        got = [(s, e) for s, e, _, k in got if k.upper() not in CONTINUOUS or not k]
        if got and set(got) == whole and not ev: continue      # the camera ignored the filter and listed everything
        ev += got
        if kind == 'AllEvent' and got: break                   # one search already covered every event type
    return ev

def event_windows(events, segs, frm, to, pad=10.0, most=0.8):
    """The parts worth checking first: each event plus pad seconds either side. None when that would not save time
    (events cover more than `most` of the footage); most=None always returns them (the "motion moments only" search)."""
    win = merge_spans(events, pad, frm, to)
    total = sum(e - s for s, e in merge_spans([(s, e) for s, e, *_ in segs], 0, frm, to))
    if not win or total <= 0: return []
    if most is not None and sum(e - s for s, e in win) > most * total: return []
    return win

def minus(span, holes):
    """The parts of span that are not covered by holes."""
    s, e = span; out = []
    for hs, he in holes:
        if he <= s or hs >= e: continue
        if hs > s: out.append((s, hs))
        s = max(s, he)
    if s < e: out.append((s, e))
    return out
def hik_download(cfg, uri, path):
    import requests
    from requests.auth import HTTPDigestAuth
    from xml.sax.saxutils import escape
    body = f'<?xml version="1.0" encoding="utf-8"?><downloadRequest><playbackURI>{escape(uri)}</playbackURI></downloadRequest>'
    with requests.get(_hik_base(cfg) + '/ISAPI/ContentMgmt/download', data=body.encode(), stream=True, timeout=60,
                      auth=HTTPDigestAuth(cfg.get('user', 'admin'), cfg['pw']), headers={'Content-Type': 'application/xml'}) as r:
        r.raise_for_status()
        with open(path, 'wb') as f:
            for chunk in r.iter_content(1 << 20): f.write(chunk)
    return path if os.path.getsize(path) > 10000 else None

def gap_at(pr, t):
    """Remembers the first part of the search that could not be checked, so the next catch-up starts there."""
    try: g = json.load(open(pr.path)).get('gap')
    except Exception: g = None
    if g is None or t < g: pr.P(gap=t)

def segment_history(a, det, label, lister, downloader, events=None, only=False):
    """Search for cameras that hand over whole recordings: list them, download each one locally, check it, delete it.
    When the camera marks events (motion, alarm...), those moments are checked first, then all the other footage."""
    pr = Progress(os.path.join(a.out, f'search_{a.cam or "default"}.json'), det, a.frm, a.to)
    pr.P(started=time.time(), msg=f'Asking the {label} camera for its list of recordings...')
    try:
        items = lister()
    except Exception as ex:
        pr.act(f'Could not read the {label} recordings: ' + repr(ex)[:150])
        pr.P(status='error', msg=f'Could not read the {label} recordings. Check the password and that the camera has recordings for these times.')
        return
    pr.act(f'The camera has {plural(len(items), "recording")} in this period')
    folder = os.path.join(a.out, '_download'); os.makedirs(folder, exist_ok=True)

    def fetch(s, ref):
        """Downloads one recording; returns (path to delete, file to check or None)."""
        path = os.path.join(folder, f'rec_{safe_name(a.cam or "cam", "cam")}_{os.getpid()}_{int(s)}.mp4')
        try:
            got = downloader(ref, path)
        except Exception as ex:
            pr.act(f'Could not download the recording at {pr.fmt(s)}: ' + repr(ex)[:100]); return path, None
        if not got: pr.act(f'Recording at {pr.fmt(s)} could not be downloaded (still being written?), skipped')
        return path, got
    def drop(path):
        try: os.remove(path)
        except Exception: pass

    if only: pr.P(events_only=True)
    # 1. quick pass: only the moments the camera marked as events
    win = []
    if events:
        pr.P(msg='Asking the camera which moments it marked as events (motion, alarm)...')
        try: win = event_windows(events(items), items, a.frm, a.to, most=None if only else 0.8)
        except Exception as ex: pr.act('Could not read the camera events, checking everything: ' + repr(ex)[:100])
        if win:
            secs = sum(e - s for s, e in win)
            pr.act(f'Quick pass: the camera marked {plural(len(win), "event")} ({round(secs / 60)} min of video). Checking those first')
            before = det.found; done = []
            todo = [(it, [w for w in win if w[0] < it[1] and w[1] > it[0]]) for it in items]
            todo = [(it, ws) for it, ws in todo if ws]
            for n, ((s, e, ref, *_), ws) in enumerate(todo, 1):
                pr.P(msg=f'Quick pass: event recording {n} of {len(todo)} ({pr.fmt(ws[0][0])})')
                path, got = fetch(s, ref)
                try:
                    if not got: continue                 # the full pass below tries this recording again
                    for ws_, we_ in ws:
                        f0 = det.found
                        check_file(got, s, det, step=1.0, start_at=max(ws_, s), stop_at=min(we_, e) - 0.01)   # the full pass starts at we_
                        done.append((max(ws_, s), min(we_, e)))
                        if det.found > f0: pr.act(f'Quick pass: {plural(det.found - f0, "possible cat")} at {pr.fmt(ws_)}')
                finally: drop(path)
            win = merge_spans(done); det.new_pass()
            pr.act(f'Quick pass done: {plural(det.found - before, "possible cat")} in the events' + ('' if only else '. Now checking all the other footage'))
            if det.found > before and not only: notify('Cat Watch', f'Quick pass found {plural(det.found - before, "possible cat photo")}. Still checking the rest')
        else:
            pr.act('The camera marked no separate events here. Use a full search to check this footage' if only else
                   'The camera marked no separate events here, so all the footage is checked')

    if only:                                             # "motion moments only": stop here
        pr.P(status='done', pos=a.to, msg='Finished (event moments only)', finished=time.time(), eta=0)
        pr.act(f'Finished: {plural(det.found, "possible cat photo")} found. Footage without events was not checked')
        notify('Cat Watch', f'Quick check finished: {plural(det.found, "possible cat photo")}')
        return
    # 2. everything else, in time order (this is what moves "checked up to" forward)
    started = time.time()
    for n, (s, e, ref, *_) in enumerate(items, 1):
        parts = minus((max(s, a.frm), min(e, a.to)), win)
        pr.P(msg=f'Downloading recording {n} of {len(items)} ({pr.fmt(s)})', pos=max(a.frm, s))
        before = det.found
        if parts:
            path, got = fetch(s, ref)
            try:
                if not got: gap_at(pr, s); continue
                pr.P(msg=f'Checking recording {n} of {len(items)} ({pr.fmt(s)})')
                end = min(e, a.to)
                for ps, pe in parts:                     # a part that stops at a quick-pass window leaves its first second to it
                    check_file(got, s, det, step=1.0, stop_at=pe if pe >= end else pe - 0.01, progress=lambda t: pr.P(pos=t), start_at=ps)
            finally: drop(path)
        el = time.time() - started; cov = max(1, min(e, a.to) - a.frm)
        pr.P(pos=min(e, a.to), eta=max(0, (a.to - min(e, a.to)) * el / cov))
        pr.act(f'Checked {pr.fmt(max(s, a.frm))} - {pr.fmt(min(e, a.to))}: ' + (plural(det.found - before, 'possible cat') if det.found - before else 'no cats')
               + ('' if parts else ' (all of it in the quick pass)'))
    pr.P(status='done', pos=a.to, msg='Finished', finished=time.time(), eta=0)
    pr.act(f'Finished: {plural(det.found, "possible cat photo")} found')
    notify('Cat Watch', f'Search finished: {plural(det.found, "possible cat photo")}')

CLOCK_TPL = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'vigi_clock.npz')
class ClockReader:
    """Reads the time (HH:MM:SS) from the clock TP-Link VIGI cameras print at the top left of every recording.
    Needed for the quick pass, where the camera jumps from one motion event to the next without saying when each one is.
    The digit shapes (vigi_clock.npz) were learned from VIGI footage; frames are read at 1280x720."""
    POS = (16, 17, 19, 20, 22, 23)                # character positions of HH MM SS in "2026-11-21 Sat. 08:09:35"
    X0, P, Y0, Y1, CY = 125.5, 15.7, 36, 74, 19
    SHIFTS = [(dx, dy) for dx in (-1.5, -0.75, 0, 0.75, 1.5) for dy in (-1, 0, 1)]
    def __init__(self, path=CLOCK_TPL):
        import cv2
        self.cv2 = cv2
        z = np.load(path); self.tpl = np.stack([z[f'd{d}'].ravel() for d in range(10)])
        self.k = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    def read(self, rgb):
        """Seconds since midnight shown on the frame, or None when the clock cannot be read with confidence."""
        cv2 = self.cv2
        if rgb.shape[1] != 1280 or rgb.shape[0] != 720: rgb = cv2.resize(rgb, (1280, 720), interpolation=cv2.INTER_AREA)
        band = cv2.cvtColor(np.ascontiguousarray(rgb[self.Y0:self.Y1]), cv2.COLOR_RGB2GRAY).astype(np.float32)
        th = cv2.morphologyEx(band, cv2.MORPH_TOPHAT, self.k)               # thin bright strokes only
        b = (np.clip((band - 200) / 55, 0, 1) * np.clip(th / 20, 0, 1)).astype(np.float32)   # and pure white
        digits, margin = [], 1.0
        for i in self.POS:
            cells = []
            for dx, dy in self.SHIFTS:
                c = cv2.getRectSubPix(b, (14, 20), (self.X0 + i * self.P + self.P / 2 + dx, self.CY + dy)).ravel()
                c = c - c.mean(); n = np.linalg.norm(c)
                cells.append(c / n if n > 1e-6 else c)
            sc = (np.stack(cells) @ self.tpl.T).max(0)
            o = np.argsort(sc); digits.append(int(o[-1])); margin = min(margin, float(sc[o[-1]] - sc[o[-2]]))
        hh, mm, ss = digits[0] * 10 + digits[1], digits[2] * 10 + digits[3], digits[4] * 10 + digits[5]
        if hh > 23 or mm > 59 or ss > 59 or margin < 0.02: return None
        return hh * 3600 + mm * 60 + ss

QUICK_MIN = float(os.environ.get('CATWATCH_QUICK_MIN', 7200))   # only searches at least this long get a quick pass

def timed_frames(frames_iter, read, day0, lo, hi, step):
    """Gives each frame of a motion-only playback its real time, from the clock printed on it.
    A reading counts only when the frame before or after agrees with it (within 12 s), so a single misread is ignored;
    frames whose clock cannot be read get the time of the frame before plus `step`. Yields (frame, time)."""
    last = None; pend = None
    def ok(t, other): return t is not None and other is not None and -10 <= other - t <= 12
    def settle(fr, t, nxt):
        nonlocal last
        good = t is not None and ((last is not None and -10 <= t - last <= 12) or ok(t, nxt))
        tt = t if good else (last + step if last is not None else None)
        if tt is not None: last = tt
        return tt
    for fr in frames_iter:
        s = read(fr); t = day0 + s if s is not None else None
        if t is not None and not (lo <= t < hi): t = None
        if pend is not None:
            tt = settle(pend[0], pend[1], t)
            if tt is not None: yield pend[0], tt
        pend = (fr, t)
    if pend is not None:
        tt = settle(pend[0], pend[1], None)
        if tt is not None: yield pend[0], tt

def vigi_quick_pass(a, det, cfg, act, P, only=False):
    """Plays only the moments the camera marked as motion, day by day, and checks them before the full search.
    Most cat visits set off motion detection, so they are found within minutes instead of hours.
    Does not move "checked up to": the full search afterwards still checks every minute.
    only=True (the "motion moments only" search): nothing follows, so say so, and show progress. Returns True if it ran."""
    import threading
    try: reader = ClockReader()
    except Exception as ex: act('Quick pass not available: ' + repr(ex)[:80]); return False
    W, H = 1280, 720; n = W * H * 3; scale = 4; step = scale / 2.0
    fmt = lambda t: datetime.datetime.fromtimestamp(t).strftime('%a %d %b %H:%M')
    def midnight(t): return datetime.datetime.combine(datetime.date.fromtimestamp(t) + datetime.timedelta(days=1), datetime.time()).timestamp()
    act('Quick check: only the moments the camera marked as motion' if only else
        'Quick pass: checking the moments the camera marked as motion first, then all the footage')
    pos = a.frm; found0 = det.found; events = 0; seconds = 0.0; busy = 0; unread = 0; ok = True
    while pos < a.to:
        day_end = midnight(pos); day0 = day_end - 86400
        P(msg=f'Quick pass: motion on {datetime.datetime.fromtimestamp(pos).strftime("%a %d %b")}, from {fmt(pos)}')
        ff = subprocess.Popen(['ffmpeg', '-v', 'error', '-f', 'mpegts', '-i', 'pipe:0', '-vf', f'fps=2,scale={W}:{H}', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        CHILDREN.append(ff); info = {}; res = {}
        def feed():
            try: res['r'] = vigi_stream(cfg['ip'], cfg.get('user', 'admin'), cfg['pw'], pos, 300, ff.stdin.write, f'{scale}/1', event_filter=1, info=info)
            except Exception as ex: res['r'] = (0, repr(ex)[:80])
            finally:
                try: ff.stdin.close()
                except Exception: pass
        th = threading.Thread(target=feed, daemon=True); th.start()
        def raw():
            while True:
                b = ff.stdout.read(n)
                if len(b) < n: return
                yield np.frombuffer(b, np.uint8).reshape(H, W, 3)
        det.reset(); got = 0; timed = 0; last = None; past_end = False
        for fr, t in timed_frames(raw(), reader.read, day0, pos - 60, day_end, step):
            got += 1
            if t > a.to: past_end = True; break
            if last is None or t - last > 12: events += 1
            elif t > last: seconds += t - last
            det.feed(fr, t); last = t; timed += 1
            if only and timed % 20 == 0: P(pos=t, msg=f'Quick check: motion at {fmt(t)}')
        ff.kill(); th.join(5)
        nb, err = res.get('r', (0, None))
        if past_end: break
        if nb < 50000:                                   # nothing came back
            if err in (0, '0', None, '') or info.get('finished'): pos = day_end; continue   # no motion left that day
            busy += 1
            if busy >= 3:
                ok = False
                act('Quick check stopped: the camera is busy. Try again in a few minutes' if only else
                    'Quick pass stopped: the camera is busy. The full search below still checks everything'); break
            time.sleep(10); continue
        busy = 0
        if timed == 0:
            unread += 1
            if unread >= 2:
                ok = False
                act("Quick check stopped: could not read the camera's on-screen clock. Use a full search instead" if only else
                    "Quick pass stopped: could not read the camera's on-screen clock. The full search below still checks everything"); break
            pos = day_end; continue
        pos = day_end if info.get('finished') or last is None else max(pos + 1, last + 1)
    new = det.found - found0
    if only:
        act(f'Quick check done: {plural(events, "motion event")} ({round(seconds / 60)} min of video), {plural(new, "possible cat")}. '
            'Footage without motion was not checked')
    else:
        act(f'Quick pass done: {plural(events, "motion event")} ({round(seconds / 60)} min of video), {plural(new, "possible cat")}. Now checking all the footage')
        if new: notify('Cat Watch', f'Quick pass found {plural(new, "possible cat photo")}. Still checking the rest')
    return ok

def history(a, det, cfg):
    """Searches past recordings. Video from the camera is checked frame by frame while it is still arriving."""
    gap = [None]; busy_seen = False
    import threading
    prog = os.path.join(a.out, f'search_{a.cam or "default"}.json')
    fmt = lambda t: datetime.datetime.fromtimestamp(t).strftime('%a %d %b %H:%M')
    lock = threading.Lock()
    def P(**k):
        with lock:
            s = {'status': 'running', 'from': a.frm, 'to': a.to, 'pos': a.frm, 'found': det.found, 'msg': ''}
            try: s.update(json.load(open(prog)))
            except Exception: pass
            s.update(k); s['found'] = det.found; s['moves'] = det.moves; write_json(prog, s)
    def act(text):
        with lock:
            try: acts = json.load(open(prog)).get('activity', [])
            except Exception: acts = []
        P(activity=(acts + [[time.time(), text]])[-40:])
    det.on_found = lambda when, c, kind='cat': act(f'Possible {"cat" if kind == "cat" else "dog or cat"} at {when.strftime("%a %d %b %H:%M:%S")} ({int(c * 100)}%)')
    det.on_move = lambda when: act(f'Movement at {when.strftime("%a %d %b %H:%M:%S")} - check the photo')
    if not os.path.exists(prog): write_json(prog, {'status': 'running', 'from': a.frm, 'to': a.to, 'pos': a.frm, 'found': 0, 'activity': []})
    scale = 4; WALL = 60; started = time.time(); pos = a.frm; fails = 0
    P(started=started)
    if getattr(a, 'events_only', False):
        P(events_only=True)
        try: ran = vigi_quick_pass(a, det, cfg, act, P, only=True)
        except Exception as ex: ran = False; act('Quick check stopped: ' + repr(ex)[:100])
        P(status='done' if ran else 'error', pos=a.to if ran else a.frm, finished=time.time(), eta=0,
          msg='Finished (motion moments only)' if ran else 'The quick check could not run. Use a full search instead')
        act(f'Finished: {plural(det.found, "possible cat photo")} found')
        notify('Cat Watch', f'Quick check finished: {plural(det.found, "possible cat photo")}')
        return
    if not a.test_chunk and a.to - a.frm >= QUICK_MIN:
        try: vigi_quick_pass(a, det, cfg, act, P)
        except Exception as ex: act('Quick pass stopped: ' + repr(ex)[:100])
        det.new_pass(); started = time.time()
    W, H = 1280, 720; n = W * H * 3
    while pos < a.to:
        base = a.test_start if a.test_chunk else pos
        P(msg=f'Receiving recordings from {fmt(base)} and checking them as they arrive')
        ff = subprocess.Popen(['ffmpeg', '-v', 'error', '-f', 'mpegts', '-i', 'pipe:0', '-vf', f'fps=2,scale={W}:{H}', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        CHILDREN.append(ff)
        res = {}
        def feed_input():
            try:
                if a.test_chunk:                        # offline test: send a local recording through the same path
                    with open(a.test_chunk, 'rb') as f:
                        tot = 0
                        while True:
                            b = f.read(1 << 20)
                            if not b: break
                            ff.stdin.write(b); tot += len(b)
                    res['r'] = (tot, None)
                else:
                    res['r'] = vigi_stream(cfg['ip'], cfg.get('user', 'admin'), cfg['pw'], base, WALL, ff.stdin.write, f'{scale}/1')
            except Exception as ex:
                res['r'] = (0, repr(ex)[:80])
            finally:
                try: ff.stdin.close()
                except Exception: pass
        th = threading.Thread(target=feed_input, daemon=True); th.start()
        det.reset(); before = det.found; mv0 = det.moves; k = 0; t = base; hit_end = False
        if fails == 0: busy_seen = False
        while True:
            b = ff.stdout.read(n)
            if len(b) < n: break
            t = base + (k / 2.0) * scale
            if t > a.to: hit_end = True; break
            det.feed(np.frombuffer(b, np.uint8).reshape(H, W, 3), t)
            if k % 20 == 0:
                el = time.time() - started; cov = max(1, t - a.frm)
                P(pos=t, eta=max(0, (a.to - t) * el / cov), msg=f'Checking {fmt(t)} as it arrives from the camera')
            k += 1
        ff.kill(); th.join(5)
        nb, err = res.get('r', (0, 'no result'))
        real = (k / 2.0) * scale
        if not hit_end and (nb < 300000 or k < 10):
            fails += 1; log(a.out, 'no video for', datetime.datetime.fromtimestamp(base).strftime('%d/%m %H:%M'), 'error', err)
            if err not in (0, '0', None, ''): busy_seen = True    # busy, not answering, or cut off: come back to it later (0 = nothing recorded)
            midnight = datetime.datetime.combine(datetime.date.fromtimestamp(base) + datetime.timedelta(days=1), datetime.time()).timestamp()
            if 0 < midnight - base <= 60 and not busy_seen:      # end of the day's recordings: go straight on to the next day
                act(f'Reached the end of {datetime.datetime.fromtimestamp(base).strftime("%a %d %b")} recordings, carrying on from midnight')
                pos = midnight; fails = 0; continue
            act(f'No video received for {fmt(base)} (camera busy or nothing recorded), trying again')
            if fails >= 4:
                act(f'Skipped 5 minutes at {fmt(base)}: the camera gave no recording')
                recent = time.time() - base < 2400       # the camera can take over 20 minutes to make new footage playable
                if (busy_seen or recent) and not gap[0]: gap[0] = base; P(gap=base)    # checked again next time
                midnight = datetime.datetime.combine(datetime.date.fromtimestamp(base) + datetime.timedelta(days=1), datetime.time()).timestamp()
                # the camera keeps each day separately: just before midnight, carry on at midnight, not 5 minutes later
                pos = midnight if 0 < midnight - base <= 300 else pos + 300
                fails = 0; busy_seen = False
            if a.test_chunk: break
            time.sleep(15); continue
        fails = 0; end = min(base + real, a.to); new = det.found - before
        el = time.time() - started; cov = max(1, end - a.frm)
        P(pos=end, eta=max(0, (a.to - end) * el / cov))
        act(f'Checked {fmt(base)} - {fmt(end)}: ' + (plural(new, 'possible cat') if new else 'no cats') + (f', {plural(det.moves - mv0, "movement")}' if det.moves - mv0 else ''))
        if a.test_chunk or hit_end: break
        pos = (base + real - 20) if real >= 90 else pos + max(real - 5, 20)
    P(status='done', pos=a.to, msg='Finished', finished=time.time(), eta=0)
    act(f'Finished: {plural(det.found, "possible cat photo")} found')
    log(a.out, 'search finished, possible cats:', det.found)
    notify('Cat Watch', f'Search finished: {plural(det.found, "possible cat photo")}')

# ---------- a short video around a photo ----------
def make_clip(a, cfg):
    """Saves the video from clip_span seconds before to clip_span seconds after clip_at, as an MP4 that plays in any browser."""
    out = a.clip_out; st = out + '.json'; span = a.clip_span; t0 = a.clip_at - span; dur = 2 * span
    def P(**k):
        try: s = json.load(open(st))
        except Exception: s = {}
        s.update(k); write_json(st, s)
    P(status='running', msg='Getting the video from the camera', started=time.time())
    raw = out + '.raw'; parts = []
    try:
        b = cfg.get('brand') or ''
        if a.files:                                            # cut from a video file someone added
            src = None
            for f in a.files:
                s, _ = file_start_time(f)
                d = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', f], capture_output=True, text=True).stdout.strip() or 0)
                if s - 5 <= a.clip_at <= s + d + 5: src = (f, s); break
            if not src: raise RuntimeError('the video file for this photo is no longer there')
            ss = max(0.0, t0 - src[1]); inp = ['-ss', f'{ss:.2f}', '-i', src[0]]
        elif 'Hikvision' in b:
            items = [it for it in hik_recordings(cfg, t0, t0 + dur) if it[1] > t0 and it[0] < t0 + dur]
            if not items: raise RuntimeError('the camera has no recording at this time')
            for n, (s, e, ref) in enumerate(items):
                p = hik_download(cfg, ref, f'{raw}.{n}.mp4')
                if p: parts.append(p)
            if not parts: raise RuntimeError('could not download the recording')
            lst = raw + '.txt'; open(lst, 'w').write(''.join(f"file '{p}'\n" for p in parts)); parts.append(lst)
            inp = ['-ss', f'{max(0.0, t0 - items[0][0]):.2f}', '-f', 'concat', '-safe', '0', '-i', lst]
        elif 'Tapo' in b:
            raise RuntimeError('videos from Tapo cameras are not supported yet; use the Tapo app')
        else:                                                  # TP-Link VIGI: play the recording back at normal speed
            wait = int(dur * 1.15 + 10)
            P(msg=f'Getting the video from the camera (about {wait} seconds)' if wait < 90 else f'Getting the video from the camera (about {round(wait / 60)} minutes)')
            pos, fails = t0, 0                                 # the camera stops after about 40 seconds, so fetch in pieces
            while pos < t0 + dur - 2 and fails < 4:
                piece = f'{raw}.{len(parts)}.ts'
                with open(piece, 'wb') as fh:
                    try: r = vigi_stream(cfg['ip'], cfg.get('user', 'admin'), cfg['pw'], pos, 70, fh.write, '1/1')
                    except Exception: r = (0, '')
                got = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', piece],
                                           capture_output=True, text=True).stdout.strip() or 0) if os.path.getsize(piece) > 200000 else 0
                if got < 2:
                    os.remove(piece); fails += 1; P(msg='The camera is busy, trying again'); time.sleep(10); continue
                parts.append(piece); pos += got - 0.5; fails = 0
                P(msg=f'Getting the video from the camera ({min(100, int(100 * (pos - t0) / dur))}%)')
            if not parts: raise RuntimeError('the camera did not send this recording (busy, or nothing recorded)')
            lst = raw + '.txt'; open(lst, 'w').write(''.join(f"file '{p}'\n" for p in parts)); parts.append(lst)
            inp = ['-f', 'concat', '-safe', '0', '-i', lst]
        P(msg='Preparing the video')
        tmp = out + '.tmp.mp4'
        r = subprocess.run(['ffmpeg', '-v', 'error', '-y'] + inp + ['-t', str(dur), '-vf', 'scale=1280:-2', '-c:v', 'libx264', '-preset', 'veryfast',
                            '-crf', '23', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', '-an', tmp], capture_output=True, text=True, timeout=600)
        if r.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 10000: raise RuntimeError('could not prepare the video')
        os.replace(tmp, out); P(status='done', msg='Ready', finished=time.time())
    except Exception as ex:
        P(status='error', msg='Could not get the video: ' + str(ex)[:150])
    finally:
        for p in parts:
            try: os.remove(p)
            except Exception: pass

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--source', default=os.environ.get('CATWATCH_SOURCE', ''), help='rtsp://user:pass@ip:554/stream1 OR a video file (live mode)')
    ap.add_argument('--name', default='camera')
    ap.add_argument('--out', default=os.path.expanduser('~/cat-watch-snapshots'))
    ap.add_argument('--model', default='auto')
    ap.add_argument('--fps', type=float, default=2.0)
    ap.add_argument('--conf', type=float, default=0.30)
    ap.add_argument('--cooldown', type=int, default=None, help='seconds between saved photos (default 600 live, 120 when searching)')
    ap.add_argument('--always-check', type=int, default=20)
    ap.add_argument('--from', dest='frm', type=float, help='search past recordings starting at this time (epoch seconds)')
    ap.add_argument('--to', type=float, help='end of the search (epoch seconds, default now)')
    ap.add_argument('--cam', help='camera id from the setup (default: the first camera)')
    ap.add_argument('--events-only', action='store_true', help='search only the moments the camera marked as motion/events (faster, can miss cats)')
    ap.add_argument('--files', nargs='+', help='check these downloaded video files (any camera brand)')
    ap.add_argument('--clip-at', type=float, help=argparse.SUPPRESS); ap.add_argument('--clip-out', help=argparse.SUPPRESS)
    ap.add_argument('--clip-span', type=float, default=10, help=argparse.SUPPRESS)
    ap.add_argument('--starts', nargs='+', help='recording start time of each file (epoch seconds, or auto)')
    ap.add_argument('--test-chunk', help=argparse.SUPPRESS); ap.add_argument('--test-start', type=float, help=argparse.SUPPRESS)
    a = ap.parse_args()
    if not a.test_chunk and os.environ.get('CATWATCH_TEST_CHUNK'):
        a.test_chunk = os.environ['CATWATCH_TEST_CHUNK']; a.test_start = float(os.environ['CATWATCH_TEST_START'])
    os.makedirs(a.out, exist_ok=True)
    cfgp = os.path.join(os.environ.get('CATWATCH_HOME', os.path.expanduser('~/.catwatch')), 'config.json')
    data = json.load(open(cfgp)) if os.path.exists(cfgp) else {}
    if a.files:
        cfg = {}                                  # video files do not belong to a camera
    elif a.clip_at and 'cams' in data:
        cfg = next((c for c in data['cams'] if c.get('id') == a.cam), {})
    elif 'cams' in data:
        cams = data['cams']; cfg = next((c for c in cams if c.get('id') == a.cam), cams[0] if cams else {})
        a.cam = cfg.get('id', a.cam)
    else:
        cfg = data
    if not a.source: a.source = cfg.get('source', '')
    if a.name == 'camera': a.name = cfg.get('name', 'camera')
    if a.clip_at: make_clip(a, cfg); return
    from ultralytics import YOLO
    mname = pick_model(a.model); dev = device_name(); model = YOLO(mname)
    if a.files:
        det = Detector(model, dev, a.out, safe_name(a.name if a.name != 'camera' else 'Video files', 'Video-files'), a.conf, a.cooldown or 120, a.always_check, live=False)
        det.mode_tag = 'FILE'
        log(a.out, 'checking video files', len(a.files)); files_mode(a, det); return
    if a.frm:
        a.to = a.to or time.time()
        if not a.test_chunk and not (cfg.get('ip') and cfg.get('pw')):
            sys.exit('Set up the camera first (python setup.py or the Cat Watch page).')
        det = Detector(model, dev, a.out, safe_name(a.name, a.cam or 'camera'), a.conf, a.cooldown or 120, a.always_check, live=False)
        log(a.out, 'searching past recordings', a.name, datetime.datetime.fromtimestamp(a.frm), '->', datetime.datetime.fromtimestamp(a.to), 'model', mname, dev)
        b = cfg.get('brand') or ''
        if 'Tapo' in b: tapo_history(a, det, cfg)
        elif 'Hikvision' in b:
            segment_history(a, det, 'Hikvision', lambda: hik_segments(cfg, a.frm, a.to), lambda uri, p: hik_download(cfg, uri, p),
                            events=lambda segs: hik_events(cfg, a.frm, a.to, segs), only=a.events_only)
        else: history(a, det, cfg)
        return
    if not a.source: sys.exit('No camera set up yet. Run: python setup.py   (or pass --source)')
    det = Detector(model, dev, a.out, safe_name(a.name, a.cam or 'camera'), a.conf, a.cooldown or 600, a.always_check, live=True)
    log(a.out, 'watching live', a.name, 'model', mname, dev)
    is_file = os.path.exists(a.source); t0 = time.time()
    fails = 0
    while True:
        started = time.time()
        for k, fr in enumerate(frames(a.source, a.fps)):
            det.feed(fr, (t0 + k / a.fps) if is_file else time.time())
        if is_file: break
        ran = time.time() - started
        fails = 0 if ran > 60 else fails + 1        # a stream that ran a while and then ended: reconnect straight away
        wait = 2 if fails == 0 else min(60, 5 * fails)
        log(a.out, f'stream ended after {int(ran)} s, reconnecting in {wait} s'); time.sleep(wait)
    log(a.out, 'finished')

if __name__ == '__main__':
    main()
