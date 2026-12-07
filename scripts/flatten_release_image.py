#!/usr/bin/env python3
"""Flatten only an exact risk-watermark HRS overlay, without running its code.

Docker create/export is used exclusively: no run/start/exec, no import --change,
no dependency rebuild. All raw image metadata except rootfs/history is retained.
Source and flattened exports must have identical filesystem semantics, including
ownership, mode, hardlinks, devices and PAX xattrs/capabilities. Timestamps are
strict except mtime on five fixed Docker init-layer scaffold paths. Only
Docker-generated etc/{hosts,hostname,resolv.conf} are excluded from comparison.
A content-addressed receipt binds the source image, its pinned base, source files,
merged layer and flat config. This is CI preparation, never a production action.
"""
from __future__ import annotations

import argparse
import base64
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
# CI 47826863057: only mtime changed on these five Docker-created init-layer
# paths; all 18,945 entries otherwise matched. Moby creates/unlinks scaffold
# nodes and updates their parent directories on each container creation:
# https://raw.githubusercontent.com/moby/moby/master/daemon/initlayer/setup_unix.go
# This is NOT a path exclusion: content, type, ownership, mode, links, devices
# and every other PAX attribute remain in the canonical filesystem proof.
SCAFFOLD_MTIME_PATHS = ('.dockerenv', 'dev', 'dev/console', 'etc', 'etc/mtab')
METADATA_NORMALIZATION = dict(version=1, mtime_only_paths=list(SCAFFOLD_MTIME_PATHS),
                              fields=['mtime', 'pax.mtime'])
FILES = ('ai_tuner/monitor/evidence_jobs.py', 'ai_tuner/monitor/risk_incidents.py',
         'scripts/collect_execution_facts.py', 'scripts/continuous_execution_facts.py')
OBSERVATION_PROFILE = 'daily-dec7-observation-fix'
PROFILES = {'risk-watermark': FILES, OBSERVATION_PROFILE: ('scripts/hrs_entry_protocol_host.py',
    'ai_tuner/ops/hrs_observation.py', 'deployment/daily-dec7-observation-fix/legacy_report_entry.py')}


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


def filesystem_proof(path, *, include_entries=False):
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
            mtime = entry.mtime
            if name in SCAFFOLD_MTIME_PATHS:
                mtime = None
                pax.pop('mtime', None)  # same timestamp, when encoded via PAX
            record = dict(mode=entry.mode, uid=entry.uid, gid=entry.gid,
                          uname=entry.uname, gname=entry.gname, mtime=mtime,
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
    proof = dict(tree_sha256=digest(records), entry_count=len(records), excluded_paths=list(EXCLUDED_PATHS),
                 metadata_normalization=copy.deepcopy(METADATA_NORMALIZATION))
    if include_entries:
        proof['entries'] = records
    return proof


def require_same_filesystem(source_path, flat_path):
    source, flat = filesystem_proof(source_path), filesystem_proof(flat_path)
    if source == flat:
        return
    # Diagnostic only: never broaden the fixed normalization policy after a mismatch.
    left = filesystem_proof(source_path, include_entries=True)['entries']
    right = filesystem_proof(flat_path, include_entries=True)['entries']
    changed = []
    for path in sorted(set(left) | set(right)):
        if left.get(path) != right.get(path):
            fields = (['entry_missing'] if path not in right else ['entry_added'] if path not in left
                      else sorted(key for key in set(left[path]) | set(right[path])
                                  if left[path].get(key) != right[path].get(key)))
            changed.append(dict(path=path[:200], fields=fields))
    diagnostic = dict(source_entry_count=source['entry_count'], flat_entry_count=flat['entry_count'],
                      source_tree_sha256=source['tree_sha256'], flat_tree_sha256=flat['tree_sha256'],
                      changed_path_count=len(changed), changed_paths=changed[:10])
    raise FlattenError('flatten filesystem roundtrip mismatch: '+json.dumps(diagnostic, sort_keys=True))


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



INDEX_TYPES = frozenset(('application/vnd.oci.image.index.v1+json',
                         'application/vnd.docker.distribution.manifest.list.v2+json'))
MANIFEST_TYPES = frozenset(('application/vnd.oci.image.manifest.v1+json',
                            'application/vnd.docker.distribution.manifest.v2+json'))
CONFIG_TYPES = frozenset(('application/vnd.oci.image.config.v1+json',
                          'application/vnd.docker.container.image.v1+json'))


def descriptor_document(descriptor, raw):
    require(isinstance(descriptor, dict) and type(descriptor.get('size')) is int
            and descriptor['size'] == len(raw) and descriptor.get('digest') == 'sha256:'+hashlib.sha256(raw).hexdigest()
            and descriptor.get('mediaType') in INDEX_TYPES | MANIFEST_TYPES,
            'saved image descriptor digest/size/type mismatch')
    document = json.loads(raw)
    require(isinstance(document, dict) and document.get('schemaVersion') == 2
            and document.get('mediaType', descriptor['mediaType']) == descriptor['mediaType'],
            'saved image descriptor document mismatch')
    return document


def selected_manifest_descriptor(document):
    descriptors = document.get('manifests')
    require(isinstance(descriptors, list), 'OCI index manifest list missing')
    selected = [item for item in descriptors if isinstance(item, dict)
                and (item.get('platform', {}).get('os') == 'linux'
                     and item.get('platform', {}).get('architecture') == 'amd64'
                     and item.get('platform', {}).get('variant') in (None, '')
                     or item.get('mediaType') in INDEX_TYPES and not item.get('platform'))
                and item.get('annotations', {}).get('vnd.docker.reference.type') != 'attestation-manifest']
    require(len(selected) == 1, 'OCI index must select exactly one linux/amd64 manifest')
    return selected[0]


def validate_image_identity(identity, inspected, *, config_sha256=None):
    """Bind Docker's config-ID OR OCI index/manifest-ID to raw config bytes.

    Descriptor JSON blobs carry no runtime environment values and are included
    verbatim in the receipt so the server can recheck every content-addressed edge.
    """
    require(isinstance(identity, dict) and identity.get('image_id') == inspected['Id']
            and valid_sha(identity.get('config_sha256'))
            and type(identity.get('config_size')) is int and identity['config_size'] > 0,
            'saved image config identity mismatch')
    if config_sha256 is not None:
        require(identity['config_sha256'] == config_sha256, 'saved image raw config digest mismatch')
    if identity.get('kind') == 'classic_config':
        require(identity['image_id'] == 'sha256:'+identity['config_sha256']
                and identity.get('descriptor_chain') == [], 'classic image config identity mismatch')
        return identity
    require(identity.get('kind') == 'oci_descriptor', 'unknown saved image identity kind')
    chain = identity.get('descriptor_chain')
    require(isinstance(chain, list) and 1 <= len(chain) <= 8, 'invalid saved image descriptor chain')
    expected = None
    for index, node in enumerate(chain):
        descriptor = node['descriptor']
        if index == 0:
            require(descriptor.get('digest') == inspected['Id'], 'OCI root does not bind inspected image ID')
            observed = inspected.get('Descriptor')
            if observed:
                require(all(observed.get(key) == descriptor.get(key) for key in ('digest', 'size', 'mediaType')),
                        'OCI root differs from inspected descriptor')
        else:
            require(descriptor == expected, 'OCI child descriptor differs from parent reference')
        try:
            raw = base64.b64decode(node['document_base64'], validate=True)
        except (ValueError, TypeError) as exc:
            raise FlattenError('invalid descriptor proof encoding') from exc
        document = descriptor_document(descriptor, raw)
        if descriptor['mediaType'] in INDEX_TYPES:
            require(index < len(chain)-1, 'OCI index chain is truncated')
            expected = selected_manifest_descriptor(document)
        else:
            require(index == len(chain)-1, 'OCI manifest must terminate descriptor chain')
            config = document.get('config', {})
            require(config.get('digest') == 'sha256:'+identity['config_sha256']
                    and config.get('size') == identity['config_size'] and config.get('mediaType') in CONFIG_TYPES,
                    'OCI manifest config descriptor mismatch')
    return identity


def saved_image_identity(path, inspected):
    config, config_sha = read_saved_config(path)
    require(config['rootfs']['diff_ids'] == inspected['RootFS']['Layers'],
            'saved parent config identity mismatch')
    with tarfile.open(path, 'r:') as archive:
        entries = members(archive)
        manifest = json.load(archive.extractfile(entries['manifest.json']))[0]
        config_size = entries[normalized_path(manifest['Config'])].size
        identity = dict(image_id=inspected['Id'], config_sha256=config_sha,
                        config_size=config_size, descriptor_chain=[])
        if inspected['Id'] == 'sha256:'+config_sha:
            identity['kind'] = 'classic_config'
            return validate_image_identity(identity, inspected)
        identity['kind'] = 'oci_descriptor'
        descriptor = inspected.get('Descriptor')
        if not descriptor:
            require('index.json' in entries and entries['index.json'].isreg(),
                    'saved parent config identity mismatch: OCI descriptor unavailable')
            index = json.load(archive.extractfile(entries['index.json']))
            matches = [item for item in index.get('manifests', []) if item.get('digest') == inspected['Id']]
            require(len(matches) == 1, 'saved parent config identity mismatch: OCI root unavailable')
            descriptor = matches[0]
        seen = set()
        for _ in range(8):
            value = descriptor.get('digest', '')
            require(re.fullmatch(r'sha256:[0-9a-f]{64}', value) and value not in seen,
                    'invalid or cyclic OCI descriptor')
            seen.add(value)
            name = 'blobs/sha256/'+value.split(':')[1]
            require(name in entries and entries[name].isreg() and entries[name].size <= 16*1024*1024,
                    'saved OCI descriptor blob missing')
            raw = archive.extractfile(entries[name]).read()
            document = descriptor_document(descriptor, raw)
            identity['descriptor_chain'].append(dict(descriptor=descriptor,
                document_base64=base64.b64encode(raw).decode('ascii')))
            if descriptor['mediaType'] in MANIFEST_TYPES:
                break
            descriptor = selected_manifest_descriptor(document)
        return validate_image_identity(identity, inspected, config_sha256=config_sha)


def exported_file(path, name, *, limit=1024*1024):
    with tarfile.open(path, 'r:') as archive:
        entries = members(archive)
        require(name in entries and entries[name].isreg() and entries[name].size <= limit,
                'required exported file unavailable')
        return archive.extractfile(entries[name]).read()


def build_flat_archive(parent_save, merged_layer, output, *, source, profile='risk-watermark', target_tag=None):
    """Build docker-save archive; runtime config/platform metadata stay exact."""
    require(valid_sha(source, 40), 'invalid source revision')
    require(profile in PROFILES, 'unreviewed flatten profile')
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
    flat['history'] = [dict(created=original.get('created'), created_by=profile+' HRS exact flatten '+source)]
    encoded = canonical(flat)
    config_sha = hashlib.sha256(encoded).hexdigest()
    if profile == OBSERVATION_PROFILE:
        require(isinstance(target_tag, str) and re.fullmatch(re.escape(REPOSITORY+':'+profile+'-'+source)+r'-[1-9][0-9]*-[1-9][0-9]*-hrs-flat', target_tag), 'exact flat load tag required')
    manifest = canonical([dict(Config=config_sha+'.json', RepoTags=[target_tag] if target_tag else [], Layers=['merged/layer.tar'])])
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


def validate_flatten_proof(proof, build_receipt, *, parent_inspect, base_inspect, flat_inspect, profile='risk-watermark'):
    """Pure bindings check for finish-build/server use; no network or execution."""
    require(proof.get('schema_version') == 1 and proof.get('profile') == profile and profile in PROFILES
            and proof.get('name') == build_receipt.get('name') == 'hrs', 'flatten scope mismatch')
    require(set(build_receipt.get('hashes', {})) == set(PROFILES[profile]), 'flatten source scope mismatch')
    if profile == OBSERVATION_PROFILE:
        validate_observation_receipt(build_receipt)
        chains = proof.get('descriptor_chains', {})
        require(set(chains) == {'parent','base','flat'}, 'complete OCI descriptor chains required')
        for prefix in chains:
            require(chains[prefix]['reference'] == proof[prefix+'_repo_digest'], 'OCI proof reference mismatch')
        parent_inspect = normalize_image_inspect(parent_inspect, chains['parent'])
        base_inspect = normalize_image_inspect(base_inspect, chains['base'])
        flat_inspect = normalize_image_inspect(flat_inspect, chains['flat'])
        parent_raw, flat_raw = descriptor_data(chains['parent'])['raw'], descriptor_data(chains['flat'])['raw']
        require(flat_raw.get('history') == [dict(created=parent_raw.get('created'), created_by=profile+' HRS exact flatten '+build_receipt['source'])], 'flatten profile history mismatch')
        preserved = lambda raw: {k:v for k,v in raw.items() if k not in ('rootfs','history')}
        require(preserved(parent_raw) == preserved(flat_raw) and proof.get('preserved_metadata_sha256') == digest(preserved(parent_raw))
                and proof.get('runtime_config_sha256') == digest(parent_raw['config']), 'raw flattened image metadata drift')
        validate_image_volumes(parent_inspect, base_inspect, flat_inspect)
        require(proof.get('preserved_guards_sha256') == digest(build_receipt['guards']), 'flatten preserved guards binding mismatch')
        version = ''.join(k+'='+build_receipt['ci_version'][k]+'\n' for k in ('GIT_SHA','DEPLOY_ID','BUILD_RUN_ID','BUILD_RUN_ATTEMPT'))
        require(proof.get('version_sha256') == hashlib.sha256(version.encode()).hexdigest(), 'flatten complete CI VERSION hash mismatch')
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
            and valid_sha(proof.get('config_sha256')), 'flatten layer or config mismatch')
    if profile == OBSERVATION_PROFILE:
        require(flat_inspect['Id'] == 'sha256:'+proof['config_sha256'], 'flatten raw config identity mismatch')
    else:
        validate_image_identity(proof.get('parent_identity'), parent_inspect)
        validate_image_identity(proof.get('flat_identity'), flat_inspect, config_sha256=proof['config_sha256'])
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
            and proof.get('excluded_paths') == list(EXCLUDED_PATHS)
            and proof.get('metadata_normalization') == METADATA_NORMALIZATION, 'flatten filesystem evidence incomplete')
    return proof


def run(*args, timeout=600):
    result = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    require(result.returncode == 0, 'Docker operation failed: '+args[1])
    return result.stdout.strip()


LAYER_TYPES = {'application/vnd.oci.image.layer.v1.tar','application/vnd.oci.image.layer.v1.tar+gzip',
               'application/vnd.oci.image.layer.v1.tar+zstd','application/vnd.docker.image.rootfs.diff.tar',
               'application/vnd.docker.image.rootfs.diff.tar.gzip'}


def exact_blob(raw, expected, size=None, *, display_newline=False):
    require(isinstance(raw, bytes) and len(raw) <= 16*1024*1024
            and (size is None or (type(size) is int and size >= 0)), 'OCI metadata size invalid')
    options = [raw]
    if display_newline and raw.endswith(b'\n'):
        options.append(raw[:-1])
        if raw.endswith(b'\r\n'):
            options.append(raw[:-2])
    valid = [v for v in options if 'sha256:'+hashlib.sha256(v).hexdigest() == expected and (size is None or len(v) == size)]
    require(len(valid) == 1, 'OCI metadata digest or size mismatch')
    return valid[0]


def registry_raw(reference):
    require(repo_digest(reference), 'exact HRS registry metadata reference required')
    result = subprocess.run(['docker','buildx','imagetools','inspect','--raw',reference], capture_output=True, timeout=120)
    require(result.returncode == 0, 'registry metadata unavailable')
    return result.stdout


def saved_config_bytes(path):
    read_saved_config(path)
    with tarfile.open(path,'r:') as archive:
        entries = members(archive)
        row, = json.load(archive.extractfile(entries['manifest.json']))
        return archive.extractfile(entries[normalized_path(row['Config'])]).read()


def capture_descriptor_chain(reference, config_raw, *, raw_reader=registry_raw):
    require(repo_digest(reference), 'exact descriptor reference required')
    root = exact_blob(raw_reader(reference), reference.split('@')[1], display_newline=True)
    obj = json.loads(root)
    require(obj.get('schemaVersion') == 2, 'OCI schema version mismatch')
    if obj.get('mediaType') in INDEX_TYPES:
        selected = [v for v in obj.get('manifests', []) if v.get('platform') == dict(os='linux',architecture='amd64')]
        require(len(selected) == 1 and selected[0].get('mediaType') in MANIFEST_TYPES, 'unique exact linux/amd64 descriptor required')
        node = selected[0]
        manifest = exact_blob(raw_reader(REPOSITORY+'@'+node['digest']), node['digest'], node['size'], display_newline=True)
    else:
        require(obj.get('mediaType') in MANIFEST_TYPES, 'unsupported OCI reference media type')
        manifest = root
    chain = dict(reference=reference, reference_bytes=base64.b64encode(root).decode(),
                 manifest_bytes=base64.b64encode(manifest).decode(), config_bytes=base64.b64encode(config_raw).decode())
    descriptor_data(chain)
    return chain


def descriptor_data(chain):
    reference = chain['reference']
    require(repo_digest(reference), 'invalid descriptor chain repository')
    try:
        root, manifest, config_raw = (base64.b64decode(chain[k], validate=True) for k in ('reference_bytes','manifest_bytes','config_bytes'))
    except Exception:
        raise FlattenError('invalid raw descriptor encoding') from None
    root = exact_blob(root, reference.split('@')[1])
    obj = json.loads(root)
    require(obj.get('schemaVersion') == 2, 'OCI index schema mismatch')
    md = 'sha256:'+hashlib.sha256(manifest).hexdigest()
    if obj.get('mediaType') in INDEX_TYPES:
        selected = [v for v in obj.get('manifests', []) if v.get('platform') == dict(os='linux',architecture='amd64')]
        require(len(selected) == 1 and selected[0].get('mediaType') in MANIFEST_TYPES, 'ambiguous OCI platform')
        exact_blob(manifest, selected[0]['digest'], selected[0]['size'])
        require(md == selected[0]['digest'], 'selected OCI manifest digest mismatch')
    else:
        require(obj.get('mediaType') in MANIFEST_TYPES and manifest == root, 'OCI direct manifest mismatch')
    node = json.loads(manifest)
    require(node.get('schemaVersion') == 2 and node.get('mediaType') in MANIFEST_TYPES, 'OCI manifest schema mismatch')
    if obj.get('mediaType') in INDEX_TYPES:
        require(node['mediaType'] == selected[0]['mediaType'], 'OCI manifest media type mismatch')
    config = node['config']
    require(config.get('mediaType') in CONFIG_TYPES, 'OCI config media type mismatch')
    exact_blob(config_raw, config['digest'], config['size'])
    raw = json.loads(config_raw)
    require(raw.get('os') == 'linux' and raw.get('architecture') == 'amd64' and not raw.get('variant')
            and raw.get('rootfs',{}).get('type') == 'layers', 'raw OCI platform/rootfs mismatch')
    require(len(node['layers']) == len(raw['rootfs']['diff_ids']) and all(v.get('mediaType') in LAYER_TYPES
            and re.fullmatch(r'sha256:[0-9a-f]{64}', v.get('digest','')) and type(v.get('size')) is int and v['size'] >= 0
            for v in node['layers']), 'OCI layer descriptors mismatch')
    return dict(raw=raw, config_id=config['digest'], reference_digest=reference.split('@')[1], manifest_digest=md,
                reference_node=obj, manifest_node=node, reference_size=len(root), manifest_size=len(manifest))


def normalize_image_inspect(image, chain):
    data = descriptor_data(chain)
    require(chain['reference'] in image.get('RepoDigests', []), 'pinned repository digest absent from daemon')
    require(image['Id'] in (data['reference_digest'],data['manifest_digest'],data['config_id']), 'unbound daemon image identity')
    descriptor = image.get('Descriptor')
    if descriptor is not None:
        choices = {data['reference_digest']:(data['reference_node']['mediaType'],data['reference_size']),
                   data['manifest_digest']:(data['manifest_node']['mediaType'],data['manifest_size'])}
        require(descriptor.get('digest') in choices and (descriptor.get('mediaType'),descriptor.get('size')) == choices[descriptor['digest']],
                'daemon descriptor differs from validated OCI chain')
    raw = data['raw']
    require(runtime_view(image['Config']) == runtime_view(raw['config']) and image['RootFS']['Layers'] == raw['rootfs']['diff_ids']
            and image.get('Os') == raw['os'] and image.get('Architecture') == raw['architecture']
            and (image.get('Variant') or None) == (raw.get('variant') or None), 'daemon config/rootfs/platform differs from raw OCI config')
    result = copy.deepcopy(image)
    result['Id'] = data['config_id']
    return result


def validate_image_volumes(*images):
    # create/export 会跳过声明的匿名卷；本次 scope 不接受双次导出同时丢文件的伪保真。
    require(all(isinstance(image.get('Config'), dict) and image['Config'].get('Volumes') in (None, {})
                for image in images), 'observation image Config.Volumes must be empty')


def validate_observation_receipt(receipt):
    require(receipt.get('profile') == OBSERVATION_PROFILE, 'explicit observation build profile required')
    guards = receipt.get('guards', {})
    require(isinstance(guards, dict) and len(guards) == 34 and not set(guards) & set(PROFILES[OBSERVATION_PROFILE])
            and all(isinstance(p, str) and normalized_path(p) == p and valid_sha(h) for p,h in guards.items()),
            'exact preserved observation guard receipt required')
    version = receipt.get('ci_version', {})
    require(set(version) == {'GIT_SHA','DEPLOY_ID','BUILD_RUN_ID','BUILD_RUN_ATTEMPT'}
            and version['GIT_SHA'] == receipt['source'] and version['DEPLOY_ID'] == receipt['deploy_id']
            and all(isinstance(version[k], str) and version[k].isdigit() and int(version[k]) > 0
                    for k in ('BUILD_RUN_ID','BUILD_RUN_ATTEMPT')), 'observation CI VERSION receipt incomplete')


def flatten_hrs_image(parent_image, base_image, source, target_tag, output, *, build_receipt, runner=run, profile='risk-watermark', raw_reader=registry_raw):
    require(repo_digest(parent_image) and repo_digest(base_image) and valid_sha(source, 40), 'pinned HRS inputs required')
    require(profile in PROFILES, 'unreviewed flatten profile')
    require(re.fullmatch(re.escape(REPOSITORY+':'+profile+'-'+source)+r'-[1-9][0-9]*-[1-9][0-9]*-hrs-flat', target_tag),
            'unapproved flatten target')
    require(build_receipt.get('name') == 'hrs' and build_receipt.get('repository') == REPOSITORY
            and build_receipt.get('base') == base_image and build_receipt.get('source') == source
            and set(build_receipt.get('hashes', {})) == set(PROFILES[profile])
            and all(valid_sha(h) for h in build_receipt['hashes'].values()), 'invalid HRS build receipt')
    if profile == OBSERVATION_PROFILE:
        validate_observation_receipt(build_receipt)
    output = Path(output); output.mkdir(parents=True, exist_ok=False)
    containers = []
    def inspect(image):
        rows = json.loads(runner('docker', 'image', 'inspect', image))
        require(isinstance(rows, list) and len(rows) == 1, 'ambiguous image inspection')
        return rows[0]
    try:
        runner('docker', 'pull', parent_image); runner('docker', 'pull', base_image)
        parent, base = inspect(parent_image), inspect(base_image)
        if profile == OBSERVATION_PROFILE:
            validate_image_volumes(parent, base)
        require(parent_image in parent.get('RepoDigests', []) and base_image in base.get('RepoDigests', []),
                'pinned image digest unavailable')
        parent_layers, base_layers = parent['RootFS']['Layers'], base['RootFS']['Layers']
        require(base_layers and len(parent_layers) > len(base_layers)
                and parent_layers[:len(base_layers)] == base_layers, 'patched parent ancestry mismatch')
        parent_save, merged = output/'parent-save.tar', output/'parent-export.tar'
        platform = ('--platform', 'linux/amd64') if profile == OBSERVATION_PROFILE else ()
        runner('docker', 'image', 'save', *platform, '--output', str(parent_save), parent_image)
        original, config_sha = read_saved_config(parent_save)
        chains = {}
        if profile == OBSERVATION_PROFILE:
            runner('docker', 'image', 'save', '--platform', 'linux/amd64', '--output', str(output/'base-save.tar'), base_image)
            chains['parent'] = capture_descriptor_chain(parent_image, saved_config_bytes(parent_save), raw_reader=raw_reader)
            chains['base'] = capture_descriptor_chain(base_image, saved_config_bytes(output/'base-save.tar'), raw_reader=raw_reader)
            parent = normalize_image_inspect(parent, chains['parent'])
            base = normalize_image_inspect(base, chains['base'])
        if profile != OBSERVATION_PROFILE:
            parent_identity = saved_image_identity(parent_save, parent)
            require(parent_identity['config_sha256'] == config_sha, 'saved parent raw config mismatch')
        require((profile != OBSERVATION_PROFILE or parent['Id'] == 'sha256:'+config_sha) and original['rootfs']['diff_ids'] == parent_layers,
                'saved parent config identity mismatch')
        identifier = runner('docker', 'create', '--network', 'none', parent_image)
        require(valid_sha(identifier), 'invalid created container identity'); containers.append(identifier)
        runner('docker', 'export', '--output', str(merged), identifier)
        exported = {**build_receipt.get('guards', {})} if profile == OBSERVATION_PROFILE else {}
        exported.update(build_receipt['hashes'])
        for relative, expected in exported.items():
            require(hashlib.sha256(exported_file(merged, 'app/'+relative, limit=32*1024*1024)).hexdigest() == expected,
                    'exported source file mismatch')
        proof = build_flat_archive(parent_save, merged, output/'flat-save.tar', source=source, profile=profile, target_tag=target_tag)
        if profile == OBSERVATION_PROFILE:
            version = dict(line.split('=',1) for line in exported_file(merged, 'app/VERSION').decode().splitlines())
            require(version == build_receipt['ci_version'], 'exported complete CI VERSION mismatch')
        require(proof['deploy_id'] == build_receipt['deploy_id'], 'exported deploy ID mismatch')
        runner('docker', 'load', '--input', str(output/'flat-save.tar'))
        # 两种 profile 均按唯一 tag 查询；daemon ID 不一定是 config digest。
        flat = inspect(target_tag)
        if profile == OBSERVATION_PROFILE:
            validate_image_volumes(flat)
            require(all(parent.get(k) == flat.get(k) for k in ('Os','Architecture','Variant')), 'loaded flatten platform mismatch')
        loaded_save = output/'flat-loaded-save.tar'
        runner('docker', 'image', 'save', *platform, '--output', str(loaded_save), target_tag)
        loaded_config, loaded_config_sha = read_saved_config(loaded_save)
        require(loaded_config_sha == proof['config_sha256']
                and flat['RootFS']['Layers'] == [proof['flat_diff_id']]
                and {k: v for k, v in loaded_config.items() if k not in ('rootfs', 'history')}
                    == {k: v for k, v in original.items() if k not in ('rootfs', 'history')}
                and runtime_view(flat['Config']) == runtime_view(parent['Config']), 'loaded flat image mismatch')
        if profile == OBSERVATION_PROFILE:
            require(saved_config_bytes(loaded_save) == saved_config_bytes(output/'flat-save.tar'), 'loaded raw flat config differs from archive')
        else:
            flat_identity = saved_image_identity(loaded_save, flat)
            require(flat_identity['config_sha256'] == proof['config_sha256'], 'loaded flat raw config mismatch')
            proof.update(parent_image_id=parent['Id'], flat_image_id=flat['Id'],
                         parent_identity=parent_identity, flat_identity=flat_identity)
        identifier = runner('docker', 'create', '--network', 'none', target_tag if profile == OBSERVATION_PROFILE else proof['flat_image_id'])
        require(valid_sha(identifier), 'invalid created flat container identity'); containers.append(identifier)
        roundtrip = output/'flat-export.tar'
        runner('docker', 'export', '--output', str(roundtrip), identifier)
        require_same_filesystem(merged, roundtrip)
        if profile != OBSERVATION_PROFILE:
            runner('docker', 'tag', proof['flat_image_id'], target_tag)
        runner('docker', 'push', target_tag)
        flat = inspect(target_tag)
        published = [ref for ref in flat.get('RepoDigests', []) if repo_digest(ref)]
        require(len(published) == 1, 'ambiguous pushed flat digest')
        if profile == OBSERVATION_PROFILE:
            chains['flat'] = capture_descriptor_chain(published[0], saved_config_bytes(output/'flat-save.tar'), raw_reader=raw_reader)
            flat = normalize_image_inspect(flat, chains['flat'])
        proof.update(schema_version=1, profile=profile, name='hrs',
            parent_repo_digest=parent_image, parent_layers=parent_layers,
            base_repo_digest=base_image, base_image_id=base['Id'], base_layers=base_layers,
            flat_repo_digest=published[0], target_tag=target_tag,
            source_hashes=build_receipt['hashes'], build_binding_sha256=digest(build_binding(build_receipt)),
            inspected_runtime_config_sha256=digest(runtime_view(parent['Config'])))
        if profile == OBSERVATION_PROFILE:
            proof['preserved_guards_sha256'] = digest(build_receipt['guards'])
            proof['descriptor_chains'] = chains
        validate_flatten_proof(proof, build_receipt, parent_inspect=parent, base_inspect=base, flat_inspect=flat, profile=profile)
        (output/'flatten-receipt.json').write_bytes(canonical(proof)+b'\n')
        return proof
    finally:
        for identifier in reversed(containers):
            runner('docker', 'rm', '--volumes', identifier)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=tuple(PROFILES), default='risk-watermark')
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--parent-image', required=True)
    parser.add_argument('--target-tag', required=True)
    parser.add_argument('--proof-output', type=Path, required=True)
    args = parser.parse_args()
    receipt = json.loads(args.receipt.read_text())
    require(not args.proof_output.exists(), 'proof output already exists')
    output = args.proof_output.with_name(args.proof_output.stem+'-work')
    proof = flatten_hrs_image(args.parent_image, receipt['base'], receipt['source'],
                              args.target_tag, output, build_receipt=receipt, profile=args.profile)
    args.proof_output.write_bytes(canonical(proof)+b'\n')
    print(json.dumps({'flat_repo_digest': proof['flat_repo_digest']}))


if __name__ == '__main__':
    main()
