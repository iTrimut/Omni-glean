"""Release builder tests use only synthetic temporary files and local source."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('release_builder_under_test', ROOT / 'tools' / 'build_release.py')
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class ReleaseBuilderTests(unittest.TestCase):
    def test_archive_is_reproducible_and_every_entry_matches_manifest(self):
        first,count = builder.archive_bytes()
        second,other_count = builder.archive_bytes()
        self.assertEqual(first, second)
        self.assertEqual(count, other_count)
        with zipfile.ZipFile(io.BytesIO(first)) as archive:
            names=archive.namelist()
            self.assertEqual(len(names), len(set(names)))
            self.assertTrue(all(name.startswith('multi-author-monitor/') for name in names))
            root='multi-author-monitor/'
            manifest=archive.read(root+'SHA256SUMS').decode('utf-8')
            entries={}
            for line in manifest.splitlines():
                digest,name=line.split('  ',1)
                self.assertNotIn(name,entries)
                entries[name]=digest
            self.assertEqual(len(entries),count)
            self.assertEqual(set(root+name for name in entries),set(names)-{root+'SHA256SUMS'})
            for name,digest in entries.items():
                self.assertEqual(hashlib.sha256(archive.read(root+name)).hexdigest(),digest)
            self.assertIn('tools/build_release.py', entries)
            self.assertIn('.github/workflows/release-checks.yml', entries)
            self.assertIn('tests/run_isolated.py', entries)
            self.assertIn('implementation/monitor/maintain.py', entries)
            self.assertIn('implementation/monitor/test_maintain.py', entries)
            self.assertFalse(any('/vendor/' in name or '/state/' in name or
                                 '/local-yeren-monitor/' in name for name in names))

    def test_rejects_links_and_private_or_external_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'repo'; root.mkdir()
            regular=root/'good.py'; regular.write_text('# synthetic',encoding='utf-8')
            self.assertEqual(builder._checked_file(root,regular)[0],'good.py')
            state=root/'state'; state.mkdir(); secret=state/'private.py'; secret.write_text('synthetic')
            with self.assertRaises(ValueError): builder._checked_file(root,secret)
            cookie=root/'douyin_cookie.txt'; cookie.write_text('synthetic')
            with self.assertRaises(ValueError): builder._checked_file(root,cookie)
            external=Path(tmp)/'external.py'; external.write_text('synthetic')
            with self.assertRaises(ValueError): builder._checked_file(root,external)
            if hasattr(os,'symlink'):
                link=root/'link.py'
                try:
                    link.symlink_to(regular)
                except OSError:
                    return  # Windows without symlink privilege.
                with self.assertRaises(ValueError): builder._checked_file(root,link)
                directory=root/'alias'; directory.symlink_to(root, target_is_directory=True)
                with self.assertRaises(ValueError): builder._checked_file(root,directory/'good.py')

    def test_existing_destination_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            destination=Path(tmp)/'artifact.zip'
            destination.write_bytes(b'previous synthetic content')
            with patch.object(builder,'archive_bytes',return_value=(b'new data',1)), \
                 redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(builder.main(['--output',str(destination)]),1)
            self.assertEqual(destination.read_bytes(),b'previous synthetic content')

    def test_parent_path_alias_does_not_confuse_absolute_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path=Path(tmp)
            parent_alias=tmp_path/'parent-alias'
            try:
                parent_alias.symlink_to(ROOT.parent, target_is_directory=True)
            except OSError:
                self.skipTest('Creating directory symlinks is unavailable on this system.')
            aliased_root=parent_alias/ROOT.name
            self.assertEqual(set(builder.selected_files(aliased_root)), set(builder.selected_files(ROOT)))
            destination=tmp_path/'aliased-build.zip'
            result=subprocess.run([sys.executable,'-B',str(aliased_root/'tools'/'build_release.py'),
                                   '--output',str(destination)], capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode,0, result.stderr)
            self.assertEqual(destination.read_bytes(),builder.archive_bytes()[0])
            direct_root_link=tmp_path/'root-link'
            direct_root_link.symlink_to(ROOT, target_is_directory=True)
            with self.assertRaises(ValueError):
                builder.selected_files(direct_root_link)


if __name__=='__main__':
    unittest.main()
