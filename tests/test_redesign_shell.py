"""Read-only shell rendering tests, without connecting to the coordinator."""
from pathlib import Path
import shutil
import subprocess
import unittest

from flask import Flask, render_template


ROOT = Path(__file__).resolve().parents[1] / 'src/music_upgrader'


class ShellTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = Flask(__name__, template_folder=str(ROOT / 'templates'))
        cls.app.jinja_env.filters['utc_time'] = lambda value: f'UTC {value}'

    def home(self, **changes):
        queue = dict(total=0, featured=None, rows=[], page=1, pages=1, scan_id=None,
                     waiting=0, active=0, resolved=0, recommendations=0, next_check_at=None)
        queue.update(changes)
        with self.app.test_request_context('/upgrades'):
            return render_template('upgrades.html', queue=queue, csrf='example')

    def test_navigation(self):
        for page, active in [('/plans/1', '/plans'), ('/find', '/find'),
                             ('/plans?watch=all', '/plans?watch=all'),
                             ('/candidates', '/upgrades'), ('/status', '/status')]:
            with self.subTest(page=page), self.app.test_request_context(page):
                html = render_template('base.html')
                self.assertEqual(html.count('aria-current="page"'), 1)
                self.assertIn(f'href="{active}" aria-current="page"', html)
                self.assertIn('aria-controls="navigation"', html)
        with self.app.test_request_context('/login'):
            html = render_template('base.html')
            self.assertNotIn('id="navigation"', html)
            self.assertIn('id="theme-choice"', html)
            self.assertNotIn('/logout', html)

    def test_empty_and_waiting(self):
        html = self.home()
        self.assertIn('Start with your library', html)
        self.assertNotIn('You’re caught up', html)
        self.assertIn('data-theme="dark"', html)
        self.assertLess(html.index('/static/theme.js'), html.index('/static/app.css'))
        self.assertIn('name="csrf" value="example"', html)
        html = self.home(scan_id='scan', waiting=3, next_check_at=1234)
        self.assertIn('3 albums are waiting', html)
        self.assertIn('UTC 1234', html)
        self.assertIn('href="/candidates?show=waiting"', html)

    def test_feature_and_other_actions_are_read_only(self):
        row = dict(title='<script>bad</script>' + 'X' * 300, artist='<img src=x>', album_id=4,
                   label='Potential upgrade', action='Compare', href='/candidates/test/albums/4',
                   tone='success', state='candidate', existing='MP3', target='FLAC estimate',
                   related=[dict(href='/plans/2', label='Another decision')])
        another = dict(row, album_id=5, title='Other', href='/plans/3', related=[], reason='Review')
        html = self.home(scan_id='scan', total=21, featured=row, rows=[another], pages=2)
        self.assertEqual(html.count('<h1>'), 1)
        self.assertNotIn('<script>', html.lower())
        self.assertNotIn('<img', html.lower())
        self.assertIn('&lt;script&gt;bad&lt;/script&gt;', html)
        self.assertIn('FLAC estimate', html)
        self.assertIn('href="/plans/2">Another decision', html)
        self.assertIn('href="/plans/3"', html)
        self.assertIn('href="/upgrades?page=2"', html)
        self.assertEqual(html.count('<form '), 1)
        self.assertIn('action="/logout" method="post"', html)

    @unittest.skipUnless(shutil.which('node'), 'Optional Node runtime unavailable')
    def test_saved_appearance_and_blocked_storage(self):
        script = """
        const assert = require('node:assert/strict');
        const vm = require('node:vm');
        const source = require('node:fs').readFileSync(process.argv[1], 'utf8');
        for (const saved of [null, 'bogus', 'blocked', 'dark', 'light', 'system']) {
          const select = {addEventListener(_, fn) { this.change = fn; }};
          const system = {matches:false, addEventListener(_, fn) { this.change = fn; }};
          const dataset = {};
          const document = {documentElement:{dataset}, getElementById:()=>select,
                            addEventListener(_, fn) { fn(); }};
          const window = {matchMedia:()=>system, addEventListener() {}};
          const localStorage = {
            getItem(key) {
              assert.equal(key, 'music-upgrader-theme');
              if (saved === 'blocked') throw Error();
              return saved;
            },
            setItem(_, value) { this.value = value; }
          };
          vm.runInNewContext(source, {document, window, localStorage});
          assert.equal(dataset.theme, ['light','system'].includes(saved) ? 'light' : 'dark');
          system.matches = true;
          system.change();
          assert.equal(dataset.theme, saved === 'light' ? 'light' : 'dark');
          select.value = 'light';
          select.change();
          assert.equal(dataset.theme, 'light');
          assert.equal(localStorage.value, 'light');
        }
        """
        subprocess.run(['node', '-e', script, str(ROOT / 'static/theme.js')], check=True)
