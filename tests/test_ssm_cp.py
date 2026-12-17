#!/usr/bin/env python3
"""Offline ssm-cp regression using a local shell in place of ssm or aws.
All test data and script copies live in TemporaryDirectory. No AWS calls.
"""
import hashlib
import io
import os
import pathlib
import runpy
import subprocess
import tarfile
import tempfile
import unittest
import zlib
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / 'ssm-cp'


class SsmCopyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='ssm-cp-test-')
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.tool = self.bin / 'ssm-cp'
        self.tool.write_bytes(SCRIPT.read_bytes())
        self.tool.chmod(0o755)
        fake = self.bin / 'ssm'
        fake.write_text('#!/bin/sh\nexec /bin/bash --noprofile --norc -i\n')
        fake.chmod(0o755)
        self.env = dict(os.environ, HOME=str(self.root), AWS_EC2_METADATA_DISABLED='true')
        for key in list(self.env):
            if key.startswith('AWS_') and key != 'AWS_EC2_METADATA_DISABLED':
                del self.env[key]

    def call(self, *args, ok=True):
        result = subprocess.run([str(self.tool), *map(str, args)], cwd=self.root,
                                env=self.env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=45)
        if ok:
            self.assertEqual(result.returncode, 0, result.stdout.decode(errors='replace') + result.stderr.decode(errors='replace'))
        else:
            self.assertNotEqual(result.returncode, 0)
        return result

    def remote(self, path):
        return 'fake:' + str(path)

    def test_sibling_ssm_resolves_alias_once_for_batch(self):
        # Exercise both real commands. Replace only AWS with an offline shell.
        fake = self.bin / 'aws'
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >> "$HOME/calls"\n'
                        'exec /bin/bash --noprofile --norc -i\n')
        fake.chmod(0o755)
        config = self.root / 'ssm.conf'
        config.write_text('[fake]\nprofile = offline\nregion = us-west-2\n'
                          'instance_id = i-0123456789abcdef0\n')
        self.env.update(PATH=str(self.bin) + os.pathsep + self.env['PATH'],
                        SSM_CONFIG=str(config))
        a, b, dest = [self.root / name for name in ('a', 'b', 'dest')]
        a.write_bytes(b'one')
        b.write_bytes(b'two')
        dest.mkdir()
        result = subprocess.run([str(SCRIPT), str(a), str(b), self.remote(dest)],
                                cwd=self.root, env=self.env, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'calls').read_text().splitlines(), [
            'ssm', 'start-session', '--profile', 'offline', '--region', 'us-west-2',
            '--target', 'i-0123456789abcdef0'])
        self.assertEqual((dest / 'a').read_bytes(), b'one')
        self.assertEqual((dest / 'b').read_bytes(), b'two')

    def test_binary_roundtrip_multiblock(self):
        data = bytes(range(256)) * 1301
        source, remote, result = [self.root / name for name in ('source.bin', 'remote.bin', 'result.bin')]
        source.write_bytes(data)
        self.call(source, self.remote(remote))
        self.assertEqual(remote.read_bytes(), data)
        self.call(self.remote(remote), result)
        self.assertEqual(result.read_bytes(), data)

    def test_empty(self):
        source = self.root / 'empty'
        source.touch()
        remote = self.root / 'empty-remote'
        self.call(source, self.remote(remote))
        self.call(self.remote(remote), self.root / 'empty-result')
        self.assertEqual(remote.read_bytes(), b'')
        self.assertEqual((self.root / 'empty-result').read_bytes(), b'')

    def test_special_paths_and_directory_destination(self):
        name = "中文 true false 空格'\";$(touch INJECTED);file.bin"
        source = self.root / name
        source.write_bytes(b'quote safety\x00\xff')
        target_dir = self.root / 'remote directory'
        target_dir.mkdir()
        self.call(source, self.remote(str(target_dir) + '/'))
        output_dir = self.root / 'local directory'
        output_dir.mkdir()
        self.call(self.remote(target_dir / name), str(output_dir) + '/')
        self.assertEqual((output_dir / name).read_bytes(), source.read_bytes())
        self.assertFalse((self.root / 'INJECTED').exists())

    def test_missing_source_both_directions(self):
        missing, dest = self.root / 'absent', self.root / 'dest'
        self.call(missing, self.remote(dest), ok=False)
        self.assertFalse(dest.exists())
        self.call(self.remote(missing), dest, ok=False)
        self.assertFalse(dest.exists())

    def test_no_overwrite_and_force_both_directions(self):
        source, dest = self.root / 'source', self.root / 'dest'
        source.write_bytes(b'new\x00')
        for upload in (True, False):
            dest.write_bytes(b'old')
            args = (source, self.remote(dest)) if upload else (self.remote(source), dest)
            self.call(*args, ok=False)
            self.assertEqual(dest.read_bytes(), b'old')
            self.call('--force', *args)
            self.assertEqual(dest.read_bytes(), source.read_bytes())

    def test_checksum_failure_preserves_destination(self):
        source, dest = self.root / 'source', self.root / 'dest'
        source.write_bytes(bytes(range(256)) * 20)
        # Corrupt the sender's final digest on the wire, in each direction.
        original = self.tool.read_text()
        for upload in (True, False):
            dest.write_bytes(b'keep original')
            changed = original.replace('send("END:" + digest.hexdigest())', 'send("END:" + "0"*64)')
            self.assertNotEqual(changed, original)
            self.tool.write_text(changed)
            args = (source, self.remote(dest)) if upload else (self.remote(source), dest)
            self.call('--force', *args, ok=False)
            self.assertEqual(dest.read_bytes(), b'keep original')
            self.assertEqual(list(self.root.glob('.ssm-cp-*')), [])

    def test_interrupted_download_cleans_partial(self):
        source, dest = self.root / 'source', self.root / 'dest'
        source.write_bytes(os.urandom(10000))
        original = self.tool.read_text()
        changed = original.replace('for offset in range(0, length, FRAME):',
                                   'for offset in range(0, length, FRAME):\n'
                                   '            if offset: raise ValueError("simulated interruption")')
        self.assertNotEqual(changed, original)
        self.tool.write_text(changed)
        self.call(self.remote(source), dest, ok=False)
        self.assertFalse(dest.exists())
        self.assertEqual(list(self.root.glob('.ssm-cp-*')), [])

    def test_interrupted_upload_cleans_partial(self):
        source, dest = self.root / 'source', self.root / 'dest'
        source.write_bytes(os.urandom(10000))
        original = self.tool.read_text()
        changed = original.replace('output.write(chunk)', 'output.write(chunk);raise ValueError("simulated interruption")')
        self.assertNotEqual(changed, original)
        self.tool.write_text(changed)
        self.call('--timeout', '2', source, self.remote(dest), ok=False)
        self.assertFalse(dest.exists())
        self.assertEqual(list(self.root.glob('.ssm-cp-*')), [])

    def test_single_file_symlink_keeps_link_name(self):
        source = self.root / 'real.bin'
        source.write_bytes(bytes(range(256)) * 19)
        link = self.root / 'link name.bin'
        link.symlink_to(source)
        remote_parent = self.root / 'remote parent'
        remote_parent.mkdir()
        self.call(link, self.remote(remote_parent))
        self.assertEqual((remote_parent / link.name).read_bytes(), source.read_bytes())
        local_parent = self.root / 'local parent'
        local_parent.mkdir()
        self.call(self.remote(link), local_parent)
        self.assertEqual((local_parent / link.name).read_bytes(), source.read_bytes())
        for upload in (True, False):
            dest = self.root / ('rejected-up' if upload else 'rejected-down')
            args = (link, self.remote(dest)) if upload else (self.remote(link), dest)
            self.call('-R', *args, ok=False)
            self.assertFalse(dest.exists())

    def test_requires_exactly_one_remote(self):
        self.call(self.root / 'a', self.root / 'b', ok=False)
        self.call(self.remote(self.root / 'a'), self.remote(self.root / 'b'), ok=False)



class SsmBatchTest(unittest.TestCase):
    call = SsmCopyTest.call
    remote = SsmCopyTest.remote

    def setUp(self):
        SsmCopyTest.setUp(self)
        self.sessions = self.root / 'sessions'
        self.fake = self.bin / 'ssm'
        self.fake.write_text('#!/bin/sh\necho start >> "$HOME/sessions"\nexec /bin/bash --noprofile --norc -i\n')
        self.env['TMPDIR'] = str(self.root)
        self.out = self.root / 'out'
        self.out.mkdir()

    def test_batch_single_session_each_way_and_original_hashes(self):
        src = self.root / 'src'
        src.mkdir()
        values = {'中文 space.csv': b'abc,123,456\n' * 100000, 'random.bin': os.urandom(131094),
                  'empty': b'', 'tiny': b'abc'}
        for name, data in values.items():
            (src / name).write_bytes(data)
        result = self.root / 'result'
        result.mkdir()
        for i, args in enumerate([([src / n for n in values], self.remote(self.out)),
                                  ([self.remote(self.out / n) for n in values], result)]):
            sources, dest = args
            run = self.call('--progress', *sources, dest)
            self.assertEqual(len(self.sessions.read_text().splitlines()), i + 1)
            self.assertEqual(run.stderr.count(b'zlib '), 1)
            self.assertEqual(len(run.stdout.splitlines()), len(values))
            for name, data in values.items():
                self.assertIn(hashlib.sha256(data).hexdigest().encode(), run.stdout)
                self.assertEqual(((self.out if i == 0 else result) / name).read_bytes(), data)

    def test_mixed_batch_with_excludes_and_uncompressed_directories(self):
        folder = self.root / 'folder'
        folder.mkdir()
        (folder / 'keep').write_bytes(b'hello')
        (folder / 'skip').write_bytes(b'no')
        file = self.root / 'file'
        file.write_bytes(os.urandom(100))
        for mode in ('auto', 'off'):
            remote = self.root / ('remote-' + mode)
            remote.mkdir()
            local = self.root / ('local-' + mode)
            local.mkdir()
            self.call('-R', '--exclude', 'skip', '--compress', mode, folder, file, self.remote(remote))
            self.call('-R', '--compress', mode, self.remote(remote / 'folder'), self.remote(remote / 'file'), local)
            self.assertEqual((local / 'file').read_bytes(), file.read_bytes())
            self.assertEqual((local / 'folder/keep').read_bytes(), b'hello')
            self.assertFalse((local / 'folder/skip').exists())
        self.assertEqual(len(self.sessions.read_text().splitlines()), 4)

    def test_forced_compression_and_off(self):
        src = self.root / 'file'
        for mode, data in [('on', b''), ('on', os.urandom(180000)), ('off', b'x' * 250000)]:
            src.write_bytes(data)
            dest = self.out / 'renamed'
            for args in [(src, self.remote(dest)), (self.remote(src), dest)]:
                run = self.call('--force', '--progress', '--compress', mode, *args)
                self.assertEqual(b'zlib ' in run.stderr, mode == 'on')
                self.assertEqual(dest.read_bytes(), data)
                self.assertEqual(run.stdout, ('Copied; SHA256 ' + hashlib.sha256(data).hexdigest() + '\n').encode())

    def test_slow_compression_keeps_session_alive(self):
        src, dest = self.root / 'data', self.out / 'copy'
        src.write_bytes(b'abcd' * 524288)
        original = self.tool.read_text()
        self.tool.write_text(original.replace('packed.write(compressor.compress(data))',
                                             'time.sleep(0.12); packed.write(compressor.compress(data))'))
        for args in [(src, self.remote(dest)), (self.remote(src), dest)]:
            self.call('--timeout', '1', '--force', *args)
            self.assertEqual(dest.read_bytes(), src.read_bytes())
        self.assertEqual(len(self.sessions.read_text().splitlines()), 2)

    def test_auto_falls_back_after_misleading_sample(self):
        src = self.root / 'mixed'
        size = 2 * 1024 * 1024
        data = bytearray(os.urandom(size))
        for start in (0, (size - 16384) // 2, size - 16384):
            data[start:start + 16384] = bytes(16384)
        src.write_bytes(data)
        mod = runpy.run_path(str(self.tool))
        with src.open('rb') as stream:
            self.assertTrue(mod['compressible'](stream, size))
        stream, info = mod['prepare'](str(src), False, [], 'auto', lambda: None)
        with stream:
            self.assertEqual(info['encoding'], 'raw')
            self.assertEqual(stream.read(), data)

    def test_reject_mixed_hosts_duplicate_names_and_missing_directory(self):
        a, b = self.root / 'a', self.root / 'b'
        a.touch()
        b.touch()
        self.call(self.remote(a), 'other:/b', self.out, ok=False)
        self.call(a, self.remote(b), self.out, ok=False)
        self.call('--force', a, a, self.remote(self.out), ok=False)
        self.call(self.remote(a), self.remote(b), self.root / 'missing', ok=False)
        self.assertFalse(self.sessions.exists())
        self.call(a, b, self.remote(self.root / 'missing'), ok=False)
        self.assertFalse((self.root / 'missing').exists())

    def test_batch_error_stops_without_reconnecting(self):
        items = [self.root / n for n in ('first', 'second', 'third')]
        for file in items:
            file.write_bytes(b'original')
        (self.out / 'second').write_bytes(b'keep')
        self.call(*items, self.remote(self.out), ok=False)
        self.assertEqual((self.out / 'first').read_bytes(), b'original')
        self.assertEqual((self.out / 'second').read_bytes(), b'keep')
        self.assertFalse((self.out / 'third').exists())
        self.assertEqual(len(self.sessions.read_text().splitlines()), 1)
        self.assertEqual(list(self.out.glob('.ssm-cp-*')), [])

    def test_compressed_content_hash_failure_preserves_destination(self):
        src = self.root / 'file'
        src.write_bytes(b'csv,' * 200000)
        dest = self.out / 'dest'
        dest.write_bytes(b'keep')
        original = self.tool.read_text()
        changed = original.replace('original=size, sha256=digest.hexdigest()', 'original=size, sha256="0"*64')
        self.assertNotEqual(original, changed)
        self.tool.write_text(changed)
        for args in [(src, self.remote(dest)), (self.remote(src), dest)]:
            self.call('--force', *args, ok=False)
            self.assertEqual(dest.read_bytes(), b'keep')
            self.assertEqual(list(self.out.glob('.ssm-cp-*')), [])

    def test_bad_streams_never_publish(self):
        mod = runpy.run_path(str(self.tool))
        data = b'x' * (1024 * 1024)
        packed = zlib.compress(data)
        for payload, size in [(packed, 1), (packed[:-1], len(data)), (packed + packed, len(data))]:
            info = dict(sha256=hashlib.sha256(data).hexdigest(), original=size)
            sink = mod['Inflate'](io.BytesIO(), info)
            with self.assertRaises(mod['ProtocolError']):
                sink.write(payload)
                sink.verify()

    def test_failed_handshake_interrupts_file_and_directory_preparation(self):
        src = self.root / 'folder'
        src.mkdir()
        with (src / 'big').open('wb') as f:
            f.truncate(128 * 1024 * 1024)
        # The fake session cannot exit until compression is underway. Every
        # additional chunk costs 25ms, so waiting for completion would take >25s.
        self.fake.write_text('#!/bin/sh\necho start >> "$HOME/sessions"\n'
                             'while [ ! -f "$HOME/started" ]; do sleep 0.02; done\nexit 1\n')
        original = self.tool.read_text()
        marker = 'open(os.path.join(os.environ["HOME"], "started"), "a").close(); time.sleep(0.025)'
        for i, (target, hook) in enumerate([(src / 'big', 'packed.write(compressor.compress(data))'),
                                             (src, 'return self.stream.read(length)')]):
            changed = original.replace(hook, marker + '; ' + hook)
            self.assertNotEqual(changed, original)
            self.tool.write_text(changed)
            run = subprocess.run([str(self.tool), '-R', '--timeout', '4', str(target), self.remote(self.out)],
                                 env=self.env, cwd=self.root, capture_output=True, timeout=3)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn(b'cannot establish session', run.stderr)
            (self.root / 'started').unlink()
            self.assertEqual(len(self.sessions.read_text().splitlines()), i + 1)
            self.assertEqual(list(self.out.iterdir()), [])
            self.assertEqual(list(self.root.glob('.ssm-cp-*')), [])


class SsmProtocolTest(unittest.TestCase):
    setUp = SsmCopyTest.setUp
    call = SsmCopyTest.call
    remote = SsmCopyTest.remote

    def test_large_roundtrip_and_progress(self):
        data = os.urandom(3 * 1024 * 1024 + 1)
        expected = ('Copied; SHA256 ' + hashlib.sha256(data).hexdigest() + '\n').encode()
        src, remote, dest = (self.root / name for name in ('src', 'remote', 'dest'))
        src.write_bytes(data)
        for label, args in [(b'Uploading', (src, self.remote(remote))),
                            (b'Downloading', (self.remote(remote), dest))]:
            result = self.call('--progress', *args)
            self.assertEqual(result.stdout, expected)
            self.assertIn(label, result.stderr)
            self.assertIn(b'100%', result.stderr)
            self.assertIn(b'/s  ETA 00:00', result.stderr)
        self.assertEqual(dest.read_bytes(), data)

    def test_progress_empty_and_noninteractive(self):
        src = self.root / 'src'
        src.touch()
        for i, opts in enumerate([[], ['--no-progress'], ['--progress']]):
            result = self.call(*opts, src, self.remote(self.root / str(i)))
            if opts == ['--progress']:
                self.assertIn(b'100%', result.stderr)
            else:
                self.assertEqual(result.stderr, b'')

    def test_window_adapts_and_stays_bounded(self):
        mod = runpy.run_path(str(self.tool))
        window = mod['Window']()
        block = mod['BLOCK']
        def sample(latency):
            offset = max(window.sample_after, window.confirmed + block)
            window.pending.append((offset, 0))
            with mock.patch('time.monotonic', return_value=latency):
                window.acknowledge(lambda: 'ACK:' + str(offset))
            return window.limit

        self.assertEqual(sample(0.1), 8 * block)
        self.assertEqual(sample(0.9), 8 * block)
        self.assertEqual(sample(2.0), 4 * block)
        for _ in range(10):
            sample(0.1)
        self.assertEqual(window.limit, mod['MAX_WINDOW'])
        for _ in range(10):
            sample(2.0)
        self.assertEqual(window.limit, 2 * block)

    def test_sender_drains_early_ack_before_filling_window(self):
        mod = runpy.run_path(str(self.tool))
        block = mod['BLOCK']
        with tempfile.TemporaryFile() as src:
            src.truncate(8 * block)
            offsets = []

            def ack():
                offsets.append(src.tell())
                return 'ACK:' + str(len(offsets) * block)

            mod['send_file'](src, 8 * block, lambda frame: None, ack, lambda: True)
            self.assertEqual(offsets, list(range(block, 9 * block, block)))

    def test_sender_pipelines_and_rejects_wrong_ack(self):
        mod = runpy.run_path(str(self.tool))
        with tempfile.TemporaryFile() as src:
            size = 4 * 1024 * 1024
            src.truncate(size)
            def bad_ack():
                self.assertEqual(src.tell(), 64 * 1024)
                return 'ACK:1'
            with self.assertRaisesRegex(mod['ProtocolError'], 'acknowledgement'):
                mod['send_file'](src, size, lambda frame: None, bad_ack, lambda: False)

    def test_source_changed_never_sends_end(self):
        mod = runpy.run_path(str(self.tool))
        frames = []
        with tempfile.TemporaryFile() as src:
            src.truncate(100)
            def mutate():
                src.truncate(101)
                return 'ACK:100'
            with self.assertRaisesRegex(mod['ProtocolError'], 'source changed'):
                mod['send_file'](src, 100, frames.append, mutate, lambda: False)
            self.assertTrue(frames)
            self.assertFalse(any(line.startswith('END:') for line in frames))

    def test_bad_frame_sizes_rejected(self):
        mod = runpy.run_path(str(self.tool))
        for value in ('END:', 'DATA:', 'DATA:YQ==', 'DATA:' + 'A' * 4100):
            with self.assertRaises(mod['ProtocolError']):
                mod['receive_file'](io.BytesIO(), 2, self.fail, lambda: value)


class SsmDirectoryCopyTest(unittest.TestCase):
    setUp = SsmCopyTest.setUp
    call = SsmCopyTest.call
    remote = SsmCopyTest.remote
    # Inherit the temporary fake SSM harness, not the single-file cases.
    def make_tree(self):
        source = self.root / "目录 true false ' quote"
        source.mkdir()
        (source / 'empty dir').mkdir()
        (source / '.hidden').write_bytes(b'hidden')
        (source / 'empty').touch()
        (source / 'random.bin').write_bytes(os.urandom(256 * 1024 + 37))
        executable = source / 'run.sh'
        executable.write_bytes(b'#!/bin/sh\nexit 0\n')
        executable.chmod(0o751)
        (source / "子目录;$(touch INJECTED)").mkdir()
        (source / "子目录;$(touch INJECTED)" / '中文 空格').write_bytes(b'contents')
        return source

    def assert_tree(self, source, dest):
        self.assertTrue(dest.is_dir())
        expected = sorted(str(p.relative_to(source)) for p in source.rglob('*'))
        self.assertEqual(expected, sorted(str(p.relative_to(dest)) for p in dest.rglob('*')))
        for item in source.rglob('*'):
            other = dest / item.relative_to(source)
            self.assertEqual(item.is_dir(), other.is_dir())
            if item.is_symlink():
                self.assertTrue(other.is_symlink())
                self.assertEqual(os.readlink(item), os.readlink(other))
            elif item.is_file():
                self.assertEqual(item.read_bytes(), other.read_bytes())
                self.assertEqual(bool(item.stat().st_mode & 0o111), bool(other.stat().st_mode & 0o111))
        self.assertFalse((self.root / 'INJECTED').exists())

    def test_directory_roundtrip_and_rename(self):
        source = self.make_tree()
        parent = self.root / 'remote parent'
        parent.mkdir()
        self.call('-R', str(source) + '/', self.remote(parent))
        remote = parent / source.name
        self.assert_tree(source, remote)
        renamed = self.root / 'renamed download'
        self.call('-R', self.remote(str(remote) + '/'), renamed)
        self.assert_tree(source, renamed)

    def test_directory_upload_rename_download_parent(self):
        source = self.make_tree()
        remote = self.root / 'upload renamed'
        self.call('-R', source, self.remote(remote))
        self.assert_tree(source, remote)
        parent = self.root / 'download parent'
        parent.mkdir()
        self.call('-R', self.remote(remote), str(parent) + '/')
        self.assert_tree(source, parent / remote.name)

    def test_empty_directory(self):
        source = self.root / 'empty directory'
        source.mkdir()
        remote, dest = self.root / 'remote empty', self.root / 'download empty'
        self.call('-R', source, self.remote(remote))
        self.call('-R', self.remote(remote), dest)
        self.assert_tree(source, dest)

    def test_directory_collision_never_removes_existing(self):
        source = self.make_tree()
        for upload in (True, False):
            parent = self.root / ('upload' if upload else 'download')
            parent.mkdir()
            target = parent / source.name
            target.mkdir()
            (target / 'keep').write_bytes(b'precious')
            args = (source, self.remote(parent)) if upload else (self.remote(source), parent)
            for opts in [('-R',), ('-R', '--force')]:
                self.call(*opts, *args, ok=False)
                self.assertEqual((target / 'keep').read_bytes(), b'precious')
                self.assertEqual(sorted(p.name for p in target.iterdir()), ['keep'])

    def test_directory_symlinks_rejected(self):
        source = self.make_tree()
        (source / 'link').symlink_to(source / '.hidden')
        for upload in (True, False):
            dest = self.root / ('bad upload' if upload else 'bad download')
            args = (source, self.remote(dest)) if upload else (self.remote(source), dest)
            self.call('-R', *args, ok=False)
            self.assertFalse(dest.exists())


    def test_dot_source_and_symlink_trailing_slash(self):
        source = self.make_tree()
        # Run from source while putting outside its tree.
        remote = self.root / 'dot-upload'
        result = subprocess.run([str(self.tool), '-R', '.', self.remote(remote)], cwd=source, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
        self.assert_tree(source, remote)
        link = self.root / 'source-link'
        link.symlink_to(source, target_is_directory=True)
        for upload in (True, False):
            dest = self.root / ('link-up' if upload else 'link-down')
            args = (str(link) + '/', self.remote(dest)) if upload else (self.remote(str(link) + '/'), dest)
            self.call('-R', *args, ok=False)
            self.assertFalse(dest.exists())

    def test_archive_temp_inside_source_is_not_included(self):
        source = self.make_tree()
        self.env['TMPDIR'] = str(source)
        remote = self.root / 'tmp-inside-upload'
        self.call('-R', source, self.remote(remote))
        self.assert_tree(source, remote)
        self.assertEqual(list(source.glob('.ssm-cp-*')), [])
        # fake remote inherits TMPDIR too; test its archive creation separately.
        dest = self.root / 'tmp-inside-download'
        self.call('-R', self.remote(source), dest)
        self.assert_tree(source, dest)
        self.assertEqual(list(source.glob('.ssm-cp-*')), [])

    def test_malicious_archives_rejected_without_partial(self):
        # Exercise the exact COMMON used both locally and by the remote helper.
        namespace = {'os': os, 'tempfile': tempfile}
        source = self.tool.read_text()
        import ast
        module = ast.parse(source)
        common = next(node.value.value for node in module.body if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'COMMON' for t in node.targets))
        exec(common, namespace)
        publish = namespace['publish_archive']
        cases = [('../escape', tarfile.REGTYPE), ('/absolute', tarfile.REGTYPE),
                 ('link', tarfile.SYMTYPE), ('hard', tarfile.LNKTYPE),
                 ('duplicate', tarfile.REGTYPE), ('a/../escape', tarfile.REGTYPE)]
        for index, (name, kind) in enumerate(cases):
            archive = self.root / ('bad-%d.tar.gz' % index)
            with tarfile.open(archive, 'w:gz') as tar:
                good = tarfile.TarInfo('good')
                good.size = 4
                tar.addfile(good, io.BytesIO(b'good'))
                bad = tarfile.TarInfo(name)
                bad.type = kind
                bad.linkname = '/tmp/escape'
                bad.size = 0
                tar.addfile(bad, io.BytesIO(b''))
                if name == 'duplicate':
                    tar.addfile(bad, io.BytesIO(b''))
            dest = self.root / ('bad-result-%d' % index)
            with self.assertRaises((ValueError, OSError)):
                publish(str(archive), str(dest))
            self.assertFalse(dest.exists())
            self.assertFalse((self.root / 'escape').exists())
            self.assertEqual(list(self.root.glob('.ssm-cp-stage-*')), [])

    def test_safe_npm_symlink_roundtrip(self):
        source = self.make_tree()
        modules = source / 'node_modules'
        (modules / '.bin').mkdir(parents=True)
        (modules / 'typescript' / 'bin').mkdir(parents=True)
        script = modules / 'typescript' / 'bin' / 'tsc'
        script.write_bytes(b'#!/usr/bin/env node\n')
        script.chmod(0o755)
        (modules / '.bin' / 'tsc').symlink_to('../typescript/bin/tsc')
        remote, dest = self.root / 'npm remote', self.root / 'npm result'
        self.call('-R', source, self.remote(remote))
        self.assert_tree(source, remote)
        self.call('-R', self.remote(remote), dest)
        self.assert_tree(source, dest)
        for upload in (True, False):
            excluded = self.root / ('excluded-link-up' if upload else 'excluded-link-down')
            args = (source, self.remote(excluded)) if upload else (self.remote(source), excluded)
            self.call('-R', '--exclude', 'typescript', *args, ok=False)
            self.assertFalse(excluded.exists())

    def test_unsafe_relative_links_rejected_both_directions(self):
        cases = {'outside': '../outside', 'missing': 'missing', 'directory': 'dir',
                 'cycle': 'link', 'chain': 'link2', 'absolute': str(self.root / 'outside')}
        (self.root / 'outside').write_bytes(b'outside')
        for case, target in cases.items():
            source = self.root / ('links-' + case)
            source.mkdir()
            (source / 'dir').mkdir()
            (source / 'file').write_bytes(b'file')
            (source / 'link').symlink_to(target)
            if case == 'chain':
                (source / 'link2').symlink_to('file')
            for upload in (True, False):
                dest = self.root / (case + ('-up' if upload else '-down'))
                args = (source, self.remote(dest)) if upload else (self.remote(source), dest)
                self.call('-R', *args, ok=False)
                self.assertFalse(dest.exists())
                self.assertEqual(list(self.root.glob('.ssm-cp-stage-*')), [])

    def test_repeated_exclude_exact_basename_both_directions(self):
        source = self.root / 'exclude source'
        source.mkdir()
        for relative in ['skip/a', 'nested/skip/b', 'nested/keep', 'skip-more/keep', 'nested/drop.tmp', 'drop.tmp']:
            path = source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(relative.encode())
        for upload in (True, False):
            dest = self.root / ('exclude-up' if upload else 'exclude-down')
            args = (source, self.remote(dest)) if upload else (self.remote(source), dest)
            self.call('-R', '--exclude', 'skip', '--exclude', 'drop.tmp', *args)
            paths = sorted(str(p.relative_to(dest)) for p in dest.rglob('*'))
            self.assertEqual(paths, ['nested', 'nested/keep', 'skip-more', 'skip-more/keep'])

    def test_archive_symlink_write_through_rejected(self):
        namespace = {'os': os, 'tempfile': tempfile}
        import ast
        module = ast.parse(self.tool.read_text())
        common = next(node.value.value for node in module.body if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'COMMON' for t in node.targets))
        exec(common, namespace)
        for index, members in enumerate([
            [('file', 'file', ''), ('link', 'link', 'file'), ('link/escape', 'file', '')],
            [('link/escape', 'file', ''), ('file', 'file', ''), ('link', 'link', 'file')],
            [('link', 'link', '../outside'), ('link/escape', 'file', '')],
            [('link', 'link', 'other'), ('other', 'link', 'file'), ('file', 'file', '')],
        ]):
            archive = self.root / ('write-through-%d.tar.gz' % index)
            with tarfile.open(archive, 'w:gz') as tar:
                for name, kind, target in members:
                    entry = tarfile.TarInfo(name)
                    if kind == 'link':
                        entry.type = tarfile.SYMTYPE
                        entry.linkname = target
                        tar.addfile(entry)
                    else:
                        entry.size = 1
                        tar.addfile(entry, io.BytesIO(b'x'))
            dest = self.root / ('write-through-%d' % index)
            with self.assertRaises((ValueError, OSError)):
                namespace['publish_archive'](str(archive), str(dest))
            self.assertFalse(dest.exists())
            self.assertEqual(list(self.root.glob('.ssm-cp-stage-*')), [])

    def test_directory_checksum_failure_no_partial(self):
        source = self.make_tree()
        original = self.tool.read_text()
        for upload in (True, False):
            dest = self.root / ('bad-up' if upload else 'bad-down')
            changed = original.replace('send("END:" + digest.hexdigest())', 'send("END:" + "0"*64)')
            self.assertNotEqual(changed, original)
            self.tool.write_text(changed)
            args = (source, self.remote(dest)) if upload else (self.remote(source), dest)
            self.call('-R', *args, ok=False)
            self.assertFalse(dest.exists())
            self.assertEqual(list(self.root.glob('.ssm-cp-*')), [])


if __name__ == '__main__':
    unittest.main()
