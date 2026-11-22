"""Tests for the events-first searches (Hikvision, TP-Link VIGI, Tapo) against simulated cameras (no network, no AI model)."""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import agent

T0 = 1795000000.0          # a fixed start time (UTC seconds)


def iso(t):
    import datetime
    return datetime.datetime.utcfromtimestamp(t).strftime('%Y-%m-%dT%H:%M:%SZ')


class FakeCamera:
    """Answers /ISAPI/ContentMgmt/search like a Hikvision camera.
    segs: (start, end, record type). honour_filter=False imitates firmware that ignores the record-type filter."""

    def __init__(self, segs, events=(), honour_filter=True, label_kind=True):
        self.segs, self.events, self.honour, self.label = segs, list(events), honour_filter, label_kind
        self.searches = []

    def post(self, url, data=None, **kw):
        body = data.decode()
        kind = re.search(r'recordType\.meta\.std-cgi\.com/?(\w*)', body).group(1)
        self.searches.append(kind)
        if not kind or not self.honour:
            rows = self.segs
        else:
            rows = [x for x in self.events if x[2].upper() == kind.upper() or kind == 'AllEvent']
        items = ''.join(
            f'<searchMatchItem><timeSpan><startTime>{iso(s)}</startTime><endTime>{iso(e)}</endTime></timeSpan>'
            f'<mediaSegmentDescriptor><playbackURI>rtsp://cam/Streaming/tracks/101/?starttime={int(s)}&amp;name=f{int(s)}</playbackURI>'
            f'</mediaSegmentDescriptor>'
            + (f'<metadataMatches><metadataDescriptor>recordType.meta.std-cgi.com/{k}</metadataDescriptor></metadataMatches>' if self.label else '')
            + '</searchMatchItem>' for s, e, k in rows)
        r = mock.Mock(status_code=200, text=f'<CMSearchResult><responseStatusStrg>OK</responseStatusStrg>'
                                            f'<matchList>{items}</matchList></CMSearchResult>')
        r.raise_for_status = lambda: None
        return r

    def get(self, url, **kw):            # /ISAPI/System/time
        return mock.Mock(ok=True, text='<Time><localTime>2026-11-21T10:00:00Z</localTime></Time>')


class FakeDetector:
    def __init__(self, cat_at=()):
        self.found = 0; self.moves = 0; self.seen = []; self.cat_at = list(cat_at)
        self.on_found = self.on_move = None

    def reset(self): pass

    def new_pass(self): self.passes = getattr(self, 'passes', 0) + 1

    def feed(self, fr, t):
        self.seen.append(t)
        for c in self.cat_at:
            if abs(t - c) < 0.6:
                self.found += 1; self.on_found(__import__('datetime').datetime.fromtimestamp(t), 0.9)


CFG = {'ip': '192.168.0.50', 'pw': 'x', 'brand': 'Hikvision', 'id': 'cam9'}


class TestHikEvents(unittest.TestCase):
    def search(self, cam, frm=T0, to=T0 + 3600):
        with mock.patch('requests.post', cam.post), mock.patch('requests.get', cam.get):
            segs = agent.hik_segments(CFG, frm, to)
            ev = agent.hik_events(CFG, frm, to, segs)
        return segs, agent.event_windows(ev, segs, frm, to)

    def test_motion_events_found(self):
        cam = FakeCamera([(T0, T0 + 3600, 'CMR')], events=[(T0 + 600, T0 + 630, 'MOTION'), (T0 + 2000, T0 + 2020, 'VMD')])
        segs, win = self.search(cam)
        self.assertEqual(segs[0][3], 'CMR')
        self.assertEqual(win, [(T0 + 590, T0 + 640), (T0 + 1990, T0 + 2030)])

    def test_all_event_search_stops_early(self):
        cam = FakeCamera([(T0, T0 + 3600, 'CMR')], events=[(T0 + 100, T0 + 110, 'MOTION')])
        self.search(cam)
        self.assertEqual(cam.searches, ['', 'AllEvent'])

    def test_events_only_keeps_wide_events(self):
        segs = [(T0 + 100, T0 + 160, 'MOTION', 'x'), (T0 + 900, T0 + 960, 'ALARM', 'y')]
        ev = [(T0 + 100, T0 + 160), (T0 + 900, T0 + 960)]                   # every recording is an event
        self.assertEqual(agent.event_windows(ev, segs, T0, T0 + 3600), [])                                # no time saved
        self.assertEqual(agent.event_windows(ev, segs, T0, T0 + 3600, most=None), [(T0 + 90, T0 + 170), (T0 + 890, T0 + 970)])

    def test_event_recordings_without_continuous(self):
        cam = FakeCamera([(T0 + 100, T0 + 160, 'MOTION'), (T0 + 900, T0 + 960, 'ALARM')])
        segs, win = self.search(cam)
        # every recording is an event, so a quick pass would not save anything: just check everything
        self.assertEqual(win, [])

    def test_camera_ignoring_the_filter(self):
        cam = FakeCamera([(T0, T0 + 1800, 'CMR'), (T0 + 1800, T0 + 3600, 'CMR')], honour_filter=False)
        segs, win = self.search(cam)
        self.assertEqual(win, [])

    def test_camera_ignoring_the_filter_without_labels(self):
        cam = FakeCamera([(T0, T0 + 1800, ''), (T0 + 1800, T0 + 3600, '')], honour_filter=False, label_kind=False)
        segs, win = self.search(cam)
        self.assertEqual(win, [])

    def test_continuous_only(self):
        cam = FakeCamera([(T0, T0 + 3600, 'CMR')])
        segs, win = self.search(cam)
        self.assertEqual(win, [])

    def test_minus_and_merge(self):
        self.assertEqual(agent.minus((0, 100), [(10, 20), (50, 60)]), [(0, 10), (20, 50), (60, 100)])
        self.assertEqual(agent.minus((0, 100), [(-5, 200)]), [])
        self.assertEqual(agent.merge_spans([(10, 20), (15, 30), (50, 55)], pad=2, lo=0, hi=54), [(8, 32), (48, 54)])


@unittest.skipUnless(shutil.which('ffmpeg'), 'needs ffmpeg')
class TestSegmentHistory(unittest.TestCase):
    """The whole search: events first, then the rest, every second checked exactly once."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='hik_test_')
        cls.video = os.path.join(cls.tmp, 'rec.mp4')
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=320x180:rate=5', '-t', '120',
                        '-pix_fmt', 'yuv420p', cls.video], check=True)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_search(self, events, cat_at=(), only=False):
        out = tempfile.mkdtemp(dir=self.tmp)
        a = mock.Mock(out=out, cam='cam9', frm=T0, to=T0 + 120)
        det = FakeDetector(cat_at)
        downloads = []

        def download(ref, path):
            downloads.append(ref); shutil.copy(self.video, path); return path
        with mock.patch.object(agent, 'notify'):
            agent.segment_history(a, det, 'Hikvision', lambda: [(T0, T0 + 120, 'uri1', 'CMR')], download,
                                  events=(lambda segs: events) if events is not None else None, only=only)
        prog = json.load(open(os.path.join(out, 'search_cam9.json')))
        return det, downloads, prog

    def test_events_checked_first_then_rest_once(self):
        det, downloads, prog = self.run_search([(T0 + 60, T0 + 65)], cat_at=[T0 + 62])
        first = [t for t in det.seen[:20]]
        self.assertTrue(all(T0 + 49 <= t <= T0 + 76 for t in first), first)     # the event window comes first
        secs = sorted(round(t - T0) for t in det.seen)
        self.assertEqual(len(secs), len(set(secs)), 'a second was checked twice')
        self.assertGreaterEqual(len(secs), 115)                                    # and nothing was left out
        self.assertEqual(len(downloads), 2)
        texts = [x[1] for x in prog['activity']]
        self.assertTrue(any(t.startswith('Quick pass: the camera marked 1 event') for t in texts), texts)
        self.assertTrue(any(t.startswith('Possible cat') for t in texts), texts)
        self.assertEqual(prog['status'], 'done')

    def test_no_events_checks_everything(self):
        det, downloads, prog = self.run_search([])
        self.assertEqual(len(downloads), 1)
        self.assertGreaterEqual(len(det.seen), 115)
        self.assertTrue(any('marked no separate events' in x[1] for x in prog['activity']))

    def test_events_only_stops_after_events(self):
        det, downloads, prog = self.run_search([(T0 + 60, T0 + 65)], cat_at=[T0 + 62], only=True)
        self.assertEqual(len(downloads), 1)                                       # no full pass
        self.assertTrue(all(T0 + 49 <= t <= T0 + 76 for t in det.seen), det.seen)
        self.assertTrue(prog.get('events_only'))
        self.assertEqual(prog['status'], 'done')
        self.assertTrue(any('without events was not checked' in x[1] for x in prog['activity']))

    def test_events_only_without_events(self):
        det, downloads, prog = self.run_search([], only=True)
        self.assertEqual(len(downloads), 0)
        self.assertEqual(det.seen, [])
        self.assertTrue(any('Use a full search' in x[1] for x in prog['activity']))

    def test_other_cameras_unchanged(self):
        det, downloads, prog = self.run_search(None)
        self.assertEqual(len(downloads), 1)
        self.assertGreaterEqual(len(det.seen), 115)
        self.assertFalse(any('Quick pass' in x[1] or 'events' in x[1] for x in prog['activity']))


def paint_clock(hh, mm, ss, bg=60):
    """A 1280x720 frame with HH:MM:SS drawn where VIGI cameras print their clock, using the learned digit shapes."""
    import cv2, numpy as np
    z = np.load(agent.CLOCK_TPL); R = agent.ClockReader
    fr = np.full((720, 1280, 3), bg, np.uint8)
    for k, d in zip(R.POS, f'{hh:02d}{mm:02d}{ss:02d}'):
        g = z[f'd{d}']; g = (g - g.min()) / (g.max() - g.min())
        cx, cy = R.X0 + k * R.P + R.P / 2, R.Y0 + R.CY
        x0, y0 = int(round(cx - 7)), int(round(cy - 10))
        fr[y0:y0 + 20, x0:x0 + 14] = np.maximum(fr[y0:y0 + 20, x0:x0 + 14], (g[..., None] > 0.45) * 255).astype(np.uint8)
    return fr


class TestVigiClock(unittest.TestCase):
    def test_reads_painted_clock(self):
        r = agent.ClockReader()
        for hh, mm, ss in [(0, 0, 0), (1, 57, 46), (12, 34, 56), (23, 59, 59), (8, 9, 35)]:
            self.assertEqual(r.read(paint_clock(hh, mm, ss)), hh * 3600 + mm * 60 + ss)

    def test_no_clock(self):
        import numpy as np
        self.assertIsNone(agent.ClockReader().read(np.full((720, 1280, 3), 90, np.uint8)))

    def test_timed_frames_ignores_one_misread(self):
        reads = {0: 100, 1: 102, 2: 9999, 3: 106, 4: None, 5: 110, 6: 500, 7: 502}   # 2: misread, 4: unreadable, 6: next event
        out = list(agent.timed_frames(iter(range(8)), lambda i: reads[i], 0, 0, 86400, 2.0))
        self.assertEqual([t for _, t in out], [100, 102, 104, 106, 108, 110, 500, 502])

    def test_timed_frames_outside_day_ignored(self):
        out = list(agent.timed_frames(iter(range(3)), lambda i: [10, 16, 18][i], 1000, 1015, 2000, 2.0))
        self.assertEqual([t for _, t in out], [1016, 1018])      # 1010 is before the search and nothing came before it


class TestSameVisit(unittest.TestCase):
    """A cat photo and a "dog or cat" photo of the same moment are one visit; movement photos are kept apart."""
    def test_cat_then_dog_same_minute(self):
        import numpy as np
        out = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, out, True)
        d = agent.Detector(None, 'cpu', out, 'front-door', live=False)
        fr = np.zeros((720, 1280, 3), np.uint8)
        with mock.patch.object(agent, 'log'):
            d.save(fr, (10, 10, 50, 50), 0.83, T0, kind='cat')
            d.save(fr, (10, 10, 50, 50), 0.52, T0 + 6, kind='dog')       # same visit: not saved again
            d.save(fr, (10, 10, 50, 50), 0.0, T0 + 4, movement=True)     # movement photos are separate
            d.save(fr, (10, 10, 50, 50), 0.60, T0 + 300, kind='dog')     # a later visit
        names = sorted(f for f in os.listdir(os.path.join(out, os.listdir(out)[0])) if not f.endswith('_crop.jpg'))
        self.assertEqual(len(names), 3, names)
        self.assertEqual(d.found, 2)


class TestEventsOnlyNotChecked(unittest.TestCase):
    """A motion-only check skips footage, so it must never move a camera's "checked up to" mark."""
    def test_update_checked_ignores_events_only(self):
        import ui
        out = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, out, True)
        cfg = {'cams': [{'id': 'cam9', 'ip': '192.168.0.50', 'name': 'x'}], 'missing_since': '2026-11-16T16:50'}
        start = ui.parse_local(cfg['missing_since'])
        info = {'from': start, 'pos': start + 7200, 'status': 'done', 'events_only': True}
        with mock.patch.object(ui, 'load', lambda: json.loads(json.dumps(cfg))), mock.patch.object(ui, 'search_info', lambda cid: info), \
                mock.patch.object(ui, 'CHECKED', os.path.join(out, 'checked.json')):
            c = ui.update_checked()
            self.assertIsNone(c['cams'][0].get('checked_until'))
            info['events_only'] = False
            c = ui.update_checked()
            self.assertEqual(c['cams'][0].get('checked_until'), start + 7200)


class FakeTapo:
    def __init__(self, events): self.events = events; self.asked = []
    def getEvents(self, s, e):
        self.asked.append((s, e)); return [{'start_time': a, 'end_time': b} for a, b in self.events if a < e and b > s]


@unittest.skipUnless(shutil.which('ffmpeg'), 'needs ffmpeg')
class TestTapoQuickPass(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        TestSegmentHistory.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_events_first_then_rest(self):
        out = tempfile.mkdtemp(dir=self.tmp)
        a = mock.Mock(out=out, cam='tapo1', frm=T0, to=T0 + 120, events_only=False)
        det = FakeDetector(); got = []
        def download(tapo, s, e, tc, folder):
            got.append((s, e)); p = os.path.join(folder, f'x{s}_{e}.mp4'); shutil.copy(self.video, p); return p
        with mock.patch.object(agent, 'tapo_recordings', lambda cfg, f, t: (FakeTapo([(T0 + 60, T0 + 65)]), 0, [(T0, T0 + 120)])), \
                mock.patch.object(agent, 'tapo_download', download), mock.patch.object(agent, 'notify'):
            agent.tapo_history(a, det, {})
        self.assertEqual(got[0], (int(T0 + 50), int(T0 + 75)))          # the event (10 s either side) is fetched first
        secs = sorted(round(t - T0) for t in det.seen)
        self.assertEqual(len(secs), len(set(secs)), 'a second was checked twice')
        self.assertGreaterEqual(len(secs), 115)
        self.assertEqual(det.passes, 1)

    def test_events_only(self):
        out = tempfile.mkdtemp(dir=self.tmp)
        a = mock.Mock(out=out, cam='tapo1', frm=T0, to=T0 + 120, events_only=True)
        det = FakeDetector(); got = []
        def download(tapo, s, e, tc, folder):
            got.append((s, e)); p = os.path.join(folder, f'x{s}_{e}.mp4'); shutil.copy(self.video, p); return p
        with mock.patch.object(agent, 'tapo_recordings', lambda cfg, f, t: (FakeTapo([(T0 + 60, T0 + 65)]), 0, [(T0, T0 + 120)])), \
                mock.patch.object(agent, 'tapo_download', download), mock.patch.object(agent, 'notify'):
            agent.tapo_history(a, det, {})
        self.assertEqual(got, [(int(T0 + 50), int(T0 + 75))])             # only the event was downloaded
        prog = json.load(open(os.path.join(out, 'search_tapo1.json')))
        self.assertTrue(prog.get('events_only')); self.assertEqual(prog['status'], 'done')

    def test_no_event_list(self):
        out = tempfile.mkdtemp(dir=self.tmp)
        a = mock.Mock(out=out, cam='tapo1', frm=T0, to=T0 + 120, events_only=False)
        det = FakeDetector()
        class NoEvents:
            def getEvents(self, s, e): raise RuntimeError('not supported')
        def download(tapo, s, e, tc, folder):
            p = os.path.join(folder, 'x.mp4'); shutil.copy(self.video, p); return p
        with mock.patch.object(agent, 'tapo_recordings', lambda cfg, f, t: (NoEvents(), 0, [(T0, T0 + 120)])), \
                mock.patch.object(agent, 'tapo_download', download), mock.patch.object(agent, 'notify'):
            agent.tapo_history(a, det, {})
        self.assertGreaterEqual(len(det.seen), 115)
        prog = json.load(open(os.path.join(out, 'search_tapo1.json')))
        self.assertTrue(any('did not give its motion events' in x[1] for x in prog['activity']))


if __name__ == '__main__':
    unittest.main()
