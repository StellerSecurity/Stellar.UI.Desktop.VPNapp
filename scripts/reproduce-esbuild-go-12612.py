"""Reproduce six esbuild compiler outputs on a disposable Linux runner."""

import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile


SDK_BASE = 'https://dl.google.com/go/'
SDK = ('go1.26.12.linux-amd64.tar.gz', 67114759,
       '625e6b3f7170876645a980a9c5813c1bba8b3182ba2d06f002b8dcbb599b9f1f')
ESBUILD = ('https://codeload.github.com/evanw/esbuild/legacy.tar.gz/bb9db84c02433fbe37b3509f53f9f3e3cc48725e',
           1997793, '96a3e9d485f33cefa1200dbed6a29787f7c7161b0bec4d42dd4b017c40cbc6b5')
SYS = ('https://proxy.golang.org/golang.org/x/sys/@v/v0.44.0.zip', 2012379,
       'f1fa1052808e6bd6eb9c5372c053b2370a582532fac5d6a4600e7a6fab190ff3')
TARGETS = {(os_name, arch) for os_name in ('darwin', 'linux', 'windows') for arch in ('arm64', 'amd64')}
TOOLS = {'bin/go': 'cmd/go', 'pkg/tool/linux_amd64/asm': 'cmd/asm',
         'pkg/tool/linux_amd64/compile': 'cmd/compile', 'pkg/tool/linux_amd64/link': 'cmd/link'}


def sha(data):
    return hashlib.sha256(data).hexdigest()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def download(url, size, digest):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    request = urllib.request.Request(url, headers={'Accept-Encoding': 'identity'})
    with opener.open(request, timeout=30) as reply:
        if reply.geturl() != url or reply.status != 200:
            raise ValueError('unexpected upstream response')
        raw = reply.read(size + 1)
    if len(raw) != size or sha(raw) != digest:
        raise ValueError('upstream archive identity mismatch')
    return raw


def write(directory, relative, data, executable=False):
    parsed = PurePosixPath(relative)
    if not relative or relative != parsed.as_posix() or parsed.is_absolute() or '..' in parsed.parts:
        raise ValueError(f'unsafe source path: {relative}')
    path = directory / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb') as handle:
        handle.write(data)
    path.chmod(0o500 if executable else 0o400)


def stage_tar(raw, prefix, destination, sdk=False):
    seen = set()
    files = 0
    expanded = 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r|gz') as archive:
        for item in archive:
            if item.isdir():
                continue
            if not item.name.startswith(prefix):
                raise ValueError('unexpected archive prefix')
            relative = item.name[len(prefix):]
            if (not sdk and relative == 'scripts/browser/esbuild.wasm.bagel' and item.issym()
                    and item.linkname == '../../npm/esbuild-wasm/esbuild.wasm'):
                continue
            if not item.isfile() or item.size > 64 * 1024**2 or relative in seen:
                raise ValueError('unexpected archive member')
            expanded += item.size
            seen.add(relative)
            if expanded > 512 * 1024**2 or len(seen) > 16000:
                raise ValueError('expanded archive limits exceeded')
            if sdk and relative.startswith(('bin/', 'pkg/tool/')) and relative not in TOOLS:
                continue
            data = archive.extractfile(item).read()
            if len(data) != item.size:
                raise ValueError('truncated archive member')
            write(destination, relative, data, executable=sdk and relative in TOOLS)
            files += 1
    if sdk and (len(seen) != 15066 or files != 15060):
        raise ValueError('SDK inventory size mismatch')


def stage_sys(raw, source):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        prefix = 'golang.org/x/sys@v0.44.0/'
        for item in archive.infolist():
            if not item.filename.startswith(prefix) or item.file_size >= 4 * 1024**2:
                raise ValueError('x/sys archive bounds')
            relative = item.filename[len(prefix):]
            if item.is_dir() or '/testdata/' in '/' + relative or relative.endswith('_test.go'):
                continue
            if stat.S_ISLNK(item.external_attr >> 16):
                raise ValueError('x/sys symlink was not expected')
            write(source / 'vendor/golang.org/x/sys', relative, archive.read(item))
    (source / 'go.mod').chmod(0o600)
    (source / 'go.mod').write_text('module github.com/evanw/esbuild\n\ngo 1.25.0\n\nrequire golang.org/x/sys v0.44.0\n')
    (source / 'go.sum').chmod(0o600)
    (source / 'go.sum').write_text('golang.org/x/sys v0.44.0 h1:ildZl3J4uzeKP07r2F++Op7E9B29JRUy+a27EibtBTQ=\ngolang.org/x/sys v0.44.0/go.mod h1:4GL1E5IUh+htKOUEOaiffhrAeqysfVGipDYzABqnCmw=\n')
    (source / 'vendor/modules.txt').write_text('# golang.org/x/sys v0.44.0\n## explicit; go 1.25.0\ngolang.org/x/sys/unix\n')


def run(command, cwd, env):
    return subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=300, check=True, text=True).stdout.strip()


def main():
    plan = json.loads(Path(sys.argv[1]).read_bytes())
    expected = plan['outputs']
    if set(expected) != {f'{os_name}/{arch}' for os_name, arch in TARGETS} or set(plan['sdk_tools']) != set(TOOLS):
        raise ValueError('exact reviewed runtime plan required')
    with tempfile.TemporaryDirectory(prefix='stellar-esbuild-reproduction-') as name:
        work = Path(name)
        sdk = work / 'sdk'
        source = work / 'source'
        stage_tar(download(SDK_BASE + SDK[0], SDK[1], SDK[2]), 'go/', sdk, sdk=True)
        stage_tar(download(*ESBUILD), 'evanw-esbuild-bb9db84/', source)
        stage_sys(download(*SYS), source)
        for rel, module in TOOLS.items():
            data = (sdk / rel).read_bytes()
            if (sha(data) != plan['sdk_tools'][rel] or data[:6] != b'\x7fELF\x02\x01'
                    or data[18:20] != b'\x3e\0' or b'go1.26.12' not in data
                    or f'path\t{module}\n'.encode() not in data):
                raise ValueError(f'SDK tool identity mismatch: {rel}')
        for item in ('home', 'temp', 'cache', 'modules', 'output', 'telemetry'):
            (work / item).mkdir(mode=0o700)
        (work / 'telemetry/mode').write_text('off\n')
        pins = {str(sdk / rel): digest for rel, digest in plan['sdk_tools'].items() if rel != 'bin/go'}
        wrapper = work / 'guard.py'
        wrapper.write_text('#!/usr/bin/python3\nimport hashlib, os, sys\npins=' + repr(pins) + '\n'
                           'path=sys.argv[1]\nif path not in pins or hashlib.sha256(open(path,"rb").read()).hexdigest()!=pins[path]:\n'
                           '    raise SystemExit("unreviewed compiler tool")\nos.execve(path,sys.argv[1:],os.environ)\n')
        wrapper.chmod(0o500)
        immutable = {path: sha(path.read_bytes()) for root in (source, sdk) for path in root.rglob('*') if path.is_file()}
        env = dict(PATH='/usr/bin:/bin', HOME=str(work / 'home'), TMPDIR=str(work / 'temp'), GOROOT=str(sdk),
                   GOCACHE=str(work / 'cache'), GOPATH=str(work / 'modules'), GOMODCACHE=str(work / 'modules'),
                   GOVCS='*:off', GOENV='off', GOTOOLCHAIN='local', GOTELEMETRY='off', GOPROXY='off', GOSUMDB='off',
                   CGO_ENABLED='0', GOWORK='off', GOFLAGS='', GOEXPERIMENT='', GOMAXPROCS='2', GOMEMLIMIT='768MiB',
                   TEST_TELEMETRY_DIR=str(work / 'telemetry'))
        if os.getuid() == 0:
            raise ValueError('compiler cannot run as root')
        offline = ['/usr/bin/sudo', '-n', '/usr/bin/unshare', '--net', '--setuid', str(os.getuid()),
                   '--setgid', str(os.getgid()), '/usr/bin/env', '-i']
        offline += [f'{key}={value}' for key, value in env.items()]
        go = str(sdk / 'bin/go')
        print(run(offline + [go, 'version'], source, env), flush=True)
        observed = {}
        for os_name, arch in sorted(TARGETS):
            target = work / 'output' / f'esbuild-{os_name}-{arch}'
            run(offline + [f'GOOS={os_name}', f'GOARCH={arch}', go, 'build', '-p=2', '-mod=vendor',
                           '-trimpath', '-buildvcs=false', '-toolexec=' + str(wrapper), '-ldflags=-linkmode=internal',
                           '-o', str(target), './cmd/esbuild'], source, env)
            data = target.read_bytes()
            observed[f'{os_name}/{arch}'] = {'sha256': sha(data), 'bytes': len(data)}
            print(json.dumps({f'{os_name}/{arch}': observed[f'{os_name}/{arch}']}), flush=True)
        if any(sha(path.read_bytes()) != digest for path, digest in immutable.items()):
            raise ValueError('build changed immutable source or toolchain files')
        if observed != expected:
            raise ValueError('cross-host reproduction mismatch')
        print('Linux reproduced all six independently built macOS outputs. No targets executed or uploaded.', flush=True)


if __name__ == '__main__':
    sys.dont_write_bytecode = True
    try:
        main()
    except subprocess.CalledProcessError as error:
        print(error.stderr[-4000:], file=sys.stderr)
        raise SystemExit(error.returncode)
