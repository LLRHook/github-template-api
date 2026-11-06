"""In-process Rust repository processing; build once before starting Flask workers."""

import ctypes
import json
from pathlib import Path
import sys


class RepositoryProcessingError(Exception):
    """Invalid upstream repository data, without raw payloads in the message."""


def library_name():
    if sys.platform == 'win32':
        return 'repository_processor.dll'
    if sys.platform == 'darwin':
        return 'librepository_processor.dylib'
    return 'librepository_processor.so'


class RepositoryProcessor:
    def __init__(self, path=None):
        path = Path(path) if path is not None else (
            Path(__file__).resolve().parent / 'build' / 'native' / library_name()
        )
        try:
            self._library = ctypes.CDLL(str(path))
            version = self._library.repository_processor_abi_version
            version.argtypes = []
            version.restype = ctypes.c_uint32
            if version() != 1:
                raise ValueError('Unsupported repository processor ABI')
            self._process = self._library.repository_processor_process
            self._process.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
            # Keep the pointer so it can be returned to the Rust allocator.
            self._process.restype = ctypes.c_void_p
            self._free = self._library.repository_processor_free
            self._free.argtypes = [ctypes.c_void_p]
            self._free.restype = None
        except (OSError, AttributeError, ValueError) as exc:
            raise RuntimeError(
                'Rust repository processor unavailable. Run python scripts/build_processor.py '
                'before starting the API.'
            ) from exc

    def process(self, operation, repositories, **options):
        try:
            payload = json.dumps(
                dict(operation=operation, repositories=repositories, **options),
                ensure_ascii=True, allow_nan=False,
            ).encode('utf-8')
            pointer = self._process(payload, len(payload))
            if not pointer:
                raise RepositoryProcessingError('Invalid response from GitHub')
            try:
                result = json.loads(ctypes.string_at(pointer))
            finally:
                self._free(pointer)
            if (not isinstance(result, dict) or 'error' in result
                    or not isinstance(result.get('data'), list)):
                raise RepositoryProcessingError('Invalid response from GitHub')
            return result['data']
        except (ValueError, TypeError, OverflowError) as exc:
            raise RepositoryProcessingError('Invalid response from GitHub') from exc
