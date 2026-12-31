"""The existing G3 pinned custody locator for the isolated research checkout."""

import json
import os
from pathlib import Path
import re
import stat

from app.services.dated_monitor_input import read_pinned
from app.services.research_artifact_budget import plain_path
from app.services.research_stock_transport_limits import STANDARD_DOCUMENT_BYTES


_SHA = re.compile(r'[a-f0-9]{64}')
_PRIVATE_ROOTS = ('research-runtime', 'Operating')


def _relative(path):
    if not isinstance(path, str) or not path or any(part in ('', '.', '..') for part in path.split('/')):
        raise ValueError('research_custody_relative_path_required')
    result = Path(path)
    if result.is_absolute() or result.parts[0] not in _PRIVATE_ROOTS:
        raise ValueError('research_custody_outside_owned_subtree')
    return result


def _pinned_digest(value):
    if not isinstance(value, str) or _SHA.fullmatch(value) is None:
        raise ValueError('research_custody_pin_required')
    return value


def _rows_without_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('research_custody_duplicate_manifest_key')
        result[key] = value
    return result


class ResearchCustody:
    def __init__(self, root, manifest_path, expected_sha256):
        root = Path(root)
        if not root.is_absolute() or not root.is_dir():
            raise ValueError('research_custody_explicit_root_required')
        self.root = plain_path(root)
        if self.root.stat().st_uid != os.getuid():
            raise ValueError('research_custody_root_owner')
        path = self.root / _relative(manifest_path)
        if not path.is_relative_to(self.root / 'Operating/config'):
            raise ValueError('research_custody_manifest_not_in_config')
        info = plain_path(path).stat()
        if (info.st_uid != os.getuid() or info.st_mode & 0o077 or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1 or info.st_size > STANDARD_DOCUMENT_BYTES):
            raise ValueError('research_custody_manifest_not_private')
        # The research process does not import the MCP saved-result reader.
        manifest = json.loads(read_pinned(path, _pinned_digest(expected_sha256)),
                              object_pairs_hook=_rows_without_duplicates)
        if set(manifest) != {'contract', 'objects'} or manifest['contract'] != 'research-artifact-relocation-v1':
            raise ValueError('research_custody_manifest_contract')
        self.entries = manifest['objects']
        targets = set()
        for original, row in self.entries.items():
            source = Path(original)
            if (not source.is_absolute() or str(source) != original or '..' in source.parts or
                    set(row) != {'kind', 'target', 'sha256'} or row['kind'] not in ('file', 'capture')):
                raise ValueError('research_custody_manifest_entry_invalid')
            target = _relative(row['target'])
            if not target.is_relative_to('research-runtime/retained') or target in targets or target.name != source.name:
                raise ValueError('research_custody_manifest_target_collision')
            targets.add(target)
            _pinned_digest(row['sha256'])

    def resolve(self, reference, *, kind='file', expected_sha256=None):
        path = Path(reference)
        if path.is_absolute():
            if str(path) != reference or '..' in path.parts:
                raise ValueError('research_custody_legacy_path_invalid')
            row = self.entries.get(reference)
            if row is not None:
                if row['kind'] != kind or row['sha256'] != expected_sha256:
                    raise ValueError('research_custody_legacy_pin_mismatch')
                path = self.root / _relative(row['target'])
            elif path.is_relative_to(self.root):
                path = self.root / _relative(str(path.relative_to(self.root)))
            else:
                raise ValueError('research_custody_legacy_path_unmapped')
        else:
            path = self.root / _relative(reference)
        result = plain_path(path)
        info = result.stat()
        expected_type = stat.S_ISDIR if kind == 'capture' else stat.S_ISREG
        if (not expected_type(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022 or
                kind=='file' and info.st_nlink!=1):
            raise ValueError('research_custody_artifact_identity')
        return result
