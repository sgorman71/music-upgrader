"""Shared UI identity and accessible navigation remain present on every page."""
import unittest
from pathlib import Path
import xml.etree.ElementTree as ET

class DesignAssetTests(unittest.TestCase):
 def test_local_identity_and_accessible_shell(self):
  root=Path(__file__).resolve().parents[1]/'src/music_upgrader'
  for name in ('logo.svg','favicon.svg'):
   self.assertTrue(ET.parse(root/'static'/name).getroot().tag.endswith('svg'))
  shell=(root/'templates/base.html').read_text()
  for token in ('rel="icon"','Skip to content','aria-label="Main navigation"','aria-current="page"','id="main-content"'):
   self.assertIn(token,shell)
  templates = {path.name: path.read_text() for path in (root/'templates').glob('*.html')}
  partials = {'attempt.html': 'plan.html', 'track-measurements.html': 'attempt.html'}
  for name, source in templates.items():
   with self.subTest(template=name):
    if name in partials:
     self.assertIn(f"include '{name}'", templates[partials[name]])
    elif name != 'base.html':
     self.assertIn("extends 'base.html'", source)
     self.assertIn('class="page-content page-', source)

 def test_every_portal_file_is_in_the_container_allowlist(self):
  repo = Path(__file__).resolve().parents[1]
  rules = (repo / '.dockerignore').read_text().splitlines()
  for folder in ('templates', 'static'):
   for path in (repo / 'src/music_upgrader' / folder).iterdir():
    if path.suffix in ('.css', '.js', '.html', '.jinja', '.svg'):
     self.assertIn('!' + path.relative_to(repo).as_posix(), rules)
