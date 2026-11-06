"""Build and stage the required native library for the current Python platform."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent


def main():
    command = [
        'cargo', 'build', '--manifest-path', str(ROOT / 'Cargo.toml'),
        '--release', '--locked', '--message-format=json-render-diagnostics',
    ]
    result = subprocess.run(command, cwd=ROOT, text=True, stdout=subprocess.PIPE)
    artifacts = []
    for line in result.stdout.splitlines():
        message = json.loads(line)
        if message.get('reason') == 'compiler-message':
            print(message['message'].get('rendered', ''), end='', file=sys.stderr)
        if (message.get('reason') == 'compiler-artifact'
                and message['target']['name'] == 'repository_processor'
                and 'cdylib' in message['target']['crate_types']):
            artifacts.extend(
                Path(filename) for filename in message['filenames']
                if Path(filename).suffix in ('.dylib', '.so', '.dll')
            )
    if result.returncode:
        return result.returncode
    if len(artifacts) != 1:
        raise RuntimeError('Cargo did not produce exactly one repository processor library')
    destination = ROOT / 'build' / 'native'
    destination.mkdir(parents=True, exist_ok=True)
    # Publish a complete file atomically; respect CARGO_TARGET_DIR without guessing
    # target paths. Build before starting workers, especially on Windows.
    with tempfile.NamedTemporaryFile(dir=destination, delete=False) as staged:
        temporary = Path(staged.name)
    try:
        shutil.copy2(artifacts[0], temporary)
        os.replace(temporary, destination / artifacts[0].name)
    finally:
        temporary.unlink(missing_ok=True)
    print('Rust repository processor staged in build/native/')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
