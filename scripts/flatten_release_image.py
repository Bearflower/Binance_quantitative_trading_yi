#!/usr/bin/env python3
"""Flatten only an exact risk-watermark HRS overlay, without running its code.

Docker create/export is used exclusively: no run/start/exec, no import --change,
no dependency rebuild. All raw image metadata except rootfs/history is retained.
Source and flattened exports must have identical filesystem semantics, including
ownership, mode, timestamps, hardlinks, devices and PAX xattrs/capabilities. Only
Docker-generated etc/{hosts,hostname,resolv.conf} are excluded from comparison.
A content-addressed receipt binds the source image, its pinned base, source files,
merged layer and flat config. This is CI preparation, never a production action.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile

REPOSITORY = 'ghcr.io/bearflower/trading-hrs'
EXCLUDED_PATHS = ('etc/hostname', 'etc/hosts', 'etc/resolv.conf')
FILES = ('ai_tuner/monitor/evidence_jobs.py', 'ai_tuner/monitor/risk_incidents.py',
         'scripts/collect_execution_facts.py', 'scripts/continuous_execution_facts.py')


class FlattenError(RuntimeError):
    pass


def require(value, message):
    if not value:
        raise FlattenError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def file_sha(path):
    with Path(path).open('rb') as handle:
        return stream_sha(handle)


def stream_sha(handle):
    result = hashlib.sha256()
    for chunk in iter(lambda: handle.read(1024*1024), b''):
        result.update(chunk)
    return result.hexdigest()


def valid_sha(value, length=64):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{'+str(length)+'}', value) is not None


def repo_digest(value):
    return isinstance(value, str) and re.fullmatch(re.escape(REPOSITORY)+r'@sha256:[0-9a-f]{64}', value) is not None


def normalized_path(name):
    require(isinstance(name, str) and name and not name.startswith('/') and '\x00' not in name,
            'unsafe archive member path')
    require('..' not in name.split('/'), 'escaping archive member path')
    path = str(PurePosixPath(name))
    require(path != '', 'empty archive path')
    return path


def members(archive):
    result = {}
    for member in archive:
        name = normalized_path(member.name)
        require(name not in result, 'duplicate normalized archive path')
        result[name] = member
    return result


def filesystem_proof(path):
    """Order-independent manifest; hardlinks normalized to full link groups."""
    with tarfile.open(path, 'r:') as archive:
        entries = members(archive)
        records, groups, roots = {}, {}, {}
        for name, entry in entries.items():
            if name in EXCLUDED_PATHS:
                continue
            require(not any(part.startswith('.wh.') for part in PurePosixPath(name).parts),
                    'merged export unexpectedly contains overlay whiteout')
            root, seen = name, set()
            while entries[root].islnk():
                require(root not in seen, 'cyclic hardlink')
                seen.add(root)
                root = normalized_path(entries[root].linkname)
                require(root in entries and root not in EXCLUDED_PATHS, 'missing or excluded hardlink target')
            if entry.islnk():
                require(entries[root].isreg(), 'hardlink target must be regular file')
            roots[name] = root
            if entry.isreg() or entry.islnk():
                groups.setdefault(root, []).append(name)
        contents = {}
        for name, root in roots.items():
            entry = entries[name]
            require(entry.isreg() or entry.islnk() or entry.isdir() or entry.issym()
                    or entry.ischr() or entry.isblk() or entry.isfifo(), 'unsupported filesystem entry')
            # path/linkpath are structural PAX fields, represented canonically by
            # name and link target/group below; preserve every other PAX attribute.
            pax = {k: v for k, v in entry.pax_headers.items() if k not in ('path', 'linkpath')}
            record = dict(mode=entry.mode, uid=entry.uid, gid=entry.gid,
                          uname=entry.uname, gname=entry.gname, mtime=entry.mtime,
                          devmajor=entry.devmajor, devminor=entry.devminor, pax=pax)
            if entry.isreg() or entry.islnk():
                if root not in contents:
                    contents[root] = stream_sha(archive.extractfile(entries[root]))
                record.update(type='file', size=entries[root].size, sha256=contents[root],
                              hardlinks=sorted(groups[root]))
            else:
                record.update(type=entry.type.decode('ascii'), linkname=entry.linkname,
                              size=entry.size)
            records[name] = record
    return dict(tree_sha256=digest(records), entry_count=len(records), excluded_paths=list(EXCLUDED_PATHS))


def read_saved_config(path):
    with tarfile.open(path, 'r:') as archive:
        entries = members(archive)
        require('manifest.json' in entries and entries['manifest.json'].isreg(), 'missing save manifest')
        manifest = json.load(archive.extractfile(entries['manifest.json']))
        require(isinstance(manifest, list) and len(manifest) == 1, 'save must contain exactly one image')
        row = manifest[0]
        name = normalized_path(row['Config'])
        require(name in entries and entries[name].isreg() and entries[name].size <= 16*1024*1024,
                'invalid raw image config')
        raw = archive.extractfile(entries[name]).read()
        config = json.loads(raw)
        require(isinstance(config, dict) and isinstance(config.get('config'), dict)
                and config.get('rootfs', {}).get('type') == 'layers', 'invalid image config')
        layers = row.get('Layers')
        diff_ids = config['rootfs'].get('diff_ids')
        paths, path_types, invalid_paths, conflicts, mapping = [], {}, 0, 0, {}
        for index, reference in enumerate(layers if isinstance(layers, list) else []):
            try:
                path = normalized_path(reference)
            except FlattenError:
                invalid_paths += 1
                continue
            paths.append(path)
            member = entries.get(path)
            kind = ('missing' if member is None else 'regular' if member.isreg()
                    else 'hardlink' if member.islnk() else 'symlink' if member.issym()
                    else 'directory' if member.isdir() else 'other')
            path_types[kind] = path_types.get(kind, 0) + 1
            if isinstance(diff_ids, list) and index < len(diff_ids):
                # Docker save may reference one deduplicated blob repeatedly.
                # Preserve positions and require the same blob to mean the same
                # uncompressed diffID everywhere; never deduplicate rootfs.
                if path in mapping and mapping[path] != diff_ids[index]:
                    conflicts += 1
                mapping[path] = diff_ids[index]
        diagnostic = dict(manifest_layers=len(layers) if isinstance(layers, list) else None,
                          rootfs_diff_ids=len(diff_ids) if isinstance(diff_ids, list) else None,
                          unique_layer_paths=len(set(paths)), path_types=path_types,
                          invalid_paths=invalid_paths, reused_path_diff_id_conflicts=conflicts)
        require(isinstance(layers, list) and isinstance(diff_ids, list)
                and len(layers) == len(diff_ids) and not invalid_paths and not conflicts
                and all(isinstance(value, str) and re.fullmatch(r'sha256:[0-9a-f]{64}', value)
                        for value in diff_ids)
                and path_types.get('regular', 0) == len(layers),
                'save layer manifest mismatch: '+json.dumps(diagnostic, sort_keys=True))
        return config, hashlib.sha256(raw).hexdigest()


def exported_file(path, name, *, limit=1024*1024):
    with tarfile.open(path, 'r:') as archive:
        entries = members(archive)
        require(name in entries and entries[name].isreg() and entries[name].size <= limit,
                'required exported file unavailable')
        return archive.extractfile(entries[name]).read()


def build_flat_archive(parent_save, merged_layer, output, *, source):
    """Build docker-save archive; runtime config/platform metadata stay exact."""
    require(valid_sha(source, 40), 'invalid source revision')
    original, parent_id = read_saved_config(parent_save)
    require(original.get('os') == 'linux' and original.get('architecture') == 'amd64', 'unsupported HRS platform')
    require(original['config'].get('Labels', {}).get('org.opencontainers.image.revision') == source,
            'parent source label mismatch')
    tree = filesystem_proof(merged_layer)
    version = exported_file(merged_layer, 'app/VERSION').decode('utf-8')
    fields = dict(line.split('=', 1) for line in version.splitlines() if '=' in line)
    require(fields.get('GIT_SHA') == source and re.fullmatch('[0-9A-F]{8}', fields.get('DEPLOY_ID', '')),
            'source VERSION mismatch')
    flat = copy.deepcopy(original)
    diff_id = 'sha256:'+file_sha(merged_layer)
    flat['rootfs'] = dict(type='layers', diff_ids=[diff_id])
    flat['history'] = [dict(created=original.get('created'), created_by='risk-watermark HRS exact flatten '+source)]
    encoded = canonical(flat)
    config_sha = hashlib.sha256(encoded).hexdigest()
    manifest = canonical([dict(Config=config_sha+'.json', RepoTags=[], Layers=['merged/layer.tar'])])
    with tarfile.open(output, 'w', format=tarfile.PAX_FORMAT) as archive:
        for name, data in ((config_sha+'.json', encoded), ('manifest.json', manifest)):
            entry = tarfile.TarInfo(name); entry.size = len(data); entry.mode = 0o644
            archive.addfile(entry, io.BytesIO(data))
        entry = tarfile.TarInfo('merged/layer.tar'); entry.size = Path(merged_layer).stat().st_size; entry.mode = 0o644
        with Path(merged_layer).open('rb') as handle:
            archive.addfile(entry, handle)
    return dict(source=source, deploy_id=fields['DEPLOY_ID'], parent_image_id='sha256:'+parent_id,
                flat_image_id='sha256:'+config_sha, flat_diff_id=diff_id, config_sha256=config_sha,
                runtime_config_sha256=digest(original['config']),
                preserved_metadata_sha256=digest({k: v for k, v in original.items() if k not in ('rootfs', 'history')}),
                version_sha256=hashlib.sha256(version.encode()).hexdigest(), **tree)


def build_binding(receipt):
    keys = ('name', 'repository', 'base', 'source', 'deploy_id', 'hashes')
    return {key: receipt[key] for key in keys}


def runtime_view(config):
    # Docker may synthesize deprecated Config.Image, which is not a runtime
    # setting. The complete raw field is still preserved in the flat config ID.
    return {key: value for key, value in config.items() if key != 'Image'}


def validate_flatten_proof(proof, build_receipt, *, parent_inspect, base_inspect, flat_inspect):
    """Pure bindings check for finish-build/server use; no network or execution."""
    require(proof.get('schema_version') == 1 and proof.get('profile') == 'risk-watermark'
            and proof.get('name') == build_receipt.get('name') == 'hrs', 'flatten scope mismatch')
    require(build_receipt.get('repository') == REPOSITORY and repo_digest(proof.get('parent_repo_digest'))
            and repo_digest(proof.get('flat_repo_digest')) and proof.get('base_repo_digest') == build_receipt.get('base')
            and repo_digest(proof.get('base_repo_digest')), 'flatten repository mismatch')
    require(proof.get('build_binding_sha256') == digest(build_binding(build_receipt))
            and proof.get('source') == build_receipt['source'] and valid_sha(proof['source'], 40)
            and proof.get('deploy_id') == build_receipt['deploy_id']
            and proof.get('source_hashes') == build_receipt['hashes'], 'flatten build receipt mismatch')
    for prefix, image in (('parent', parent_inspect), ('base', base_inspect), ('flat', flat_inspect)):
        require(proof.get(prefix+'_image_id') == image['Id']
                and proof[prefix+'_repo_digest'] in image.get('RepoDigests', []), 'flatten image identity mismatch')
    parent_layers, base_layers = parent_inspect['RootFS']['Layers'], base_inspect['RootFS']['Layers']
    require(proof.get('parent_layers') == parent_layers and proof.get('base_layers') == base_layers
            and base_layers and len(parent_layers) > len(base_layers)
            and parent_layers[:len(base_layers)] == base_layers, 'flatten parent ancestry mismatch')
    require(flat_inspect['RootFS']['Layers'] == [proof.get('flat_diff_id')]
            and re.fullmatch(r'sha256:[0-9a-f]{64}', proof.get('flat_diff_id', ''))
            and proof['flat_image_id'] == 'sha256:'+proof.get('config_sha256', ''), 'flatten layer or config mismatch')
    require(runtime_view(parent_inspect['Config']) == runtime_view(flat_inspect['Config'])
            and proof.get('inspected_runtime_config_sha256') == digest(runtime_view(parent_inspect['Config'])),
            'flatten runtime configuration mismatch')
    require(all(image.get('Os') == 'linux' and image.get('Architecture') == 'amd64'
                for image in (parent_inspect, flat_inspect))
            and parent_inspect.get('Variant') == flat_inspect.get('Variant'), 'flatten platform mismatch')
    require(flat_inspect['Config'].get('Labels', {}).get('org.opencontainers.image.revision') == proof['source'],
            'flatten source label mismatch')
    require(all(valid_sha(proof.get(key)) for key in ('tree_sha256', 'runtime_config_sha256',
            'preserved_metadata_sha256', 'version_sha256')) and proof.get('entry_count', 0) > 0
            and proof.get('excluded_paths') == list(EXCLUDED_PATHS), 'flatten filesystem evidence incomplete')
    return proof


def run(*args, timeout=600):
    result = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    require(result.returncode == 0, 'Docker operation failed: '+args[1])
    return result.stdout.strip()


def flatten_hrs_image(parent_image, base_image, source, target_tag, output, *, build_receipt, runner=run):
    require(repo_digest(parent_image) and repo_digest(base_image) and valid_sha(source, 40), 'pinned HRS inputs required')
    require(re.fullmatch(re.escape(REPOSITORY+':risk-watermark-'+source)+r'-[1-9][0-9]*-[1-9][0-9]*-hrs-flat', target_tag),
            'unapproved flatten target')
    require(build_receipt.get('name') == 'hrs' and build_receipt.get('repository') == REPOSITORY
            and build_receipt.get('base') == base_image and build_receipt.get('source') == source
            and set(build_receipt.get('hashes', {})) == set(FILES)
            and all(valid_sha(h) for h in build_receipt['hashes'].values()), 'invalid HRS build receipt')
    output = Path(output); output.mkdir(parents=True, exist_ok=False)
    containers = []
    def inspect(image):
        rows = json.loads(runner('docker', 'image', 'inspect', image))
        require(isinstance(rows, list) and len(rows) == 1, 'ambiguous image inspection')
        return rows[0]
    try:
        runner('docker', 'pull', parent_image); runner('docker', 'pull', base_image)
        parent, base = inspect(parent_image), inspect(base_image)
        require(parent_image in parent.get('RepoDigests', []) and base_image in base.get('RepoDigests', []),
                'pinned image digest unavailable')
        parent_layers, base_layers = parent['RootFS']['Layers'], base['RootFS']['Layers']
        require(base_layers and len(parent_layers) > len(base_layers)
                and parent_layers[:len(base_layers)] == base_layers, 'patched parent ancestry mismatch')
        parent_save, merged = output/'parent-save.tar', output/'parent-export.tar'
        runner('docker', 'image', 'save', '--output', str(parent_save), parent_image)
        original, config_sha = read_saved_config(parent_save)
        require(parent['Id'] == 'sha256:'+config_sha and original['rootfs']['diff_ids'] == parent_layers,
                'saved parent config identity mismatch')
        identifier = runner('docker', 'create', '--network', 'none', parent_image)
        require(valid_sha(identifier), 'invalid created container identity'); containers.append(identifier)
        runner('docker', 'export', '--output', str(merged), identifier)
        for relative, expected in build_receipt['hashes'].items():
            require(hashlib.sha256(exported_file(merged, 'app/'+relative, limit=32*1024*1024)).hexdigest() == expected,
                    'exported source file mismatch')
        proof = build_flat_archive(parent_save, merged, output/'flat-save.tar', source=source)
        require(proof['deploy_id'] == build_receipt['deploy_id'], 'exported deploy ID mismatch')
        runner('docker', 'load', '--input', str(output/'flat-save.tar'))
        flat = inspect(proof['flat_image_id'])
        require(flat['Id'] == proof['flat_image_id'] and flat['RootFS']['Layers'] == [proof['flat_diff_id']]
                and runtime_view(flat['Config']) == runtime_view(parent['Config']), 'loaded flat image mismatch')
        identifier = runner('docker', 'create', '--network', 'none', proof['flat_image_id'])
        require(valid_sha(identifier), 'invalid created flat container identity'); containers.append(identifier)
        roundtrip = output/'flat-export.tar'
        runner('docker', 'export', '--output', str(roundtrip), identifier)
        require(filesystem_proof(roundtrip) == filesystem_proof(merged), 'flatten filesystem roundtrip mismatch')
        runner('docker', 'tag', proof['flat_image_id'], target_tag)
        runner('docker', 'push', target_tag)
        flat = inspect(target_tag)
        published = [ref for ref in flat.get('RepoDigests', []) if repo_digest(ref)]
        require(len(published) == 1, 'ambiguous pushed flat digest')
        proof.update(schema_version=1, profile='risk-watermark', name='hrs',
            parent_repo_digest=parent_image, parent_layers=parent_layers,
            base_repo_digest=base_image, base_image_id=base['Id'], base_layers=base_layers,
            flat_repo_digest=published[0], target_tag=target_tag,
            source_hashes=build_receipt['hashes'], build_binding_sha256=digest(build_binding(build_receipt)),
            inspected_runtime_config_sha256=digest(runtime_view(parent['Config'])))
        validate_flatten_proof(proof, build_receipt, parent_inspect=parent, base_inspect=base, flat_inspect=flat)
        (output/'flatten-receipt.json').write_bytes(canonical(proof)+b'\n')
        return proof
    finally:
        for identifier in reversed(containers):
            runner('docker', 'rm', '--volumes', identifier)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--parent-image', required=True)
    parser.add_argument('--target-tag', required=True)
    parser.add_argument('--proof-output', type=Path, required=True)
    args = parser.parse_args()
    receipt = json.loads(args.receipt.read_text())
    require(not args.proof_output.exists(), 'proof output already exists')
    output = args.proof_output.with_name(args.proof_output.stem+'-work')
    proof = flatten_hrs_image(args.parent_image, receipt['base'], receipt['source'],
                              args.target_tag, output, build_receipt=receipt)
    args.proof_output.write_bytes(canonical(proof)+b'\n')
    print(json.dumps({'flat_repo_digest': proof['flat_repo_digest']}))


if __name__ == '__main__':
    main()
