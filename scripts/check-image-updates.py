#!/usr/bin/env python3
import os
import sys
import re
import urllib.request
import urllib.error
import json
import tempfile
from concurrent.futures import ThreadPoolExecutor

# Check for virtual environment redirection if dependencies are missing
try:
    import yaml
except ImportError:
    script_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for venv in ['.venv', 'venv']:
        venv_python = os.path.join(script_dir, venv, 'bin', 'python3')
        if os.path.exists(venv_python):
            if venv_python != sys.executable:
                os.execv(venv_python, [venv_python] + sys.argv)
    print("❌ Error: Missing required dependency 'pyyaml'.", file=sys.stderr)
    print("👉 Please run 'make init' to set up the virtual environment.", file=sys.stderr)
    sys.exit(1)

def atomic_write(path, content, validate_yaml=False):
    """Write content to path atomically (same-dir tempfile + os.replace).

    A truncated or corrupted in-place write leaves the repo un-bootable
    (compose and build-traefik parse these files on every run): write to a
    tempfile in the target directory, optionally parse-validate it as YAML,
    then swap it in with os.replace (atomic on POSIX).
    """
    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=os.path.dirname(os.path.abspath(path)) or '.',
        prefix='.tmp-', suffix=os.path.basename(path))
    try:
        with os.fdopen(tmp_fd, 'w', encoding='utf-8') as f:
            f.write(content)
        if validate_yaml:
            with open(tmp_path, 'r', encoding='utf-8') as f:
                yaml.safe_load(f)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

# Regex to parse semantic version parts
SEMVER_REGEX = re.compile(r'^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?(?:[-+.](.*))?$')

def parse_version(tag):
    """
    Parses a version tag into a sortable tuple.
    Returns (major, minor, patch, build_number, suffix, original_tag).
    """
    match = SEMVER_REGEX.match(tag)
    if not match:
        # For non-semver tags (e.g. date-based tags), return them as string sort fallback
        return (-1, -1, -1, -1, tag, tag)
    
    parts = match.groups()
    major = int(parts[0])
    minor = int(parts[1]) if parts[1] is not None else 0
    patch = int(parts[2]) if parts[2] is not None else 0
    build = int(parts[3]) if parts[3] is not None else 0
    suffix = parts[4] if parts[4] is not None else ""
    return (major, minor, patch, build, suffix, tag)

def suffix_sort_key(suffix):
    """
    Numeric-aware sort key for a base-distribution suffix, so CVE-driven base
    rebuilds rank as newer: 'alpine3.24' -> (3, 24), 'alpine3.9' -> (3, 9),
    'slim' -> (). Numeric parsing keeps alpine3.9 < alpine3.24 (string compare
    would not).
    """
    if not suffix:
        return ()
    return tuple(int(n) for n in re.findall(r'\d+', suffix))

def version_sort_key(parsed):
    """Full sortable key: semver components first, then the base suffix."""
    return (parsed[0], parsed[1], parsed[2], parsed[3], suffix_sort_key(parsed[4]))

def is_prerelease(suffix):
    """
    Detects if a suffix represents a pre-release version or CI/nightly build
    (e.g., rc, beta, alpha, dev, or long numeric build identifiers).
    """
    if not suffix:
        return False
    # If the suffix is purely numeric and has length >= 6 (e.g. 25893932881 or 20260602)
    if suffix.isdigit() and len(suffix) >= 6:
        return True
    
    # Split the suffix by non-alphanumeric characters (hyphens, dots, underscores)
    parts = re.split(r'[^a-zA-Z0-9]', suffix.lower())
    prerelease_keywords = {'rc', 'beta', 'alpha', 'dev', 'canary', 'nightly', 'pre', 'next', 'snapshot', 'unstable'}
    for part in parts:
        if part in prerelease_keywords:
            return True
        if re.match(r'^(?:rc|beta|alpha|dev|pre)\d+$', part):
            return True
    return False

def is_same_flavor(current_parsed, candidate_tag):
    """
    Checks if candidate_tag has the same flavor/suffix suffix pattern as current_parsed.
    For example:
      - '9.1.0-alpine' flavor is 'alpine'. Only tags with '-alpine' are candidates.
      - 'v3.7.1' has no suffix. Only tags without suffix are candidates.
    """
    _, _, _, _, current_suffix, _ = current_parsed
    candidate_parsed = parse_version(candidate_tag)
    _, _, _, _, candidate_suffix, _ = candidate_parsed
    
    # If the current tag is not a pre-release, do not suggest a pre-release candidate
    if not is_prerelease(current_suffix) and is_prerelease(candidate_suffix):
        return False
    
    # Normalize suffixes by lowercase and stripping digits (e.g. 'alpine3.23' -> 'alpine')
    def normalize_suffix(s):
        if not s:
            return ""
        s = s.lower()
        # Remove numbers and dots to match generic flavors like 'alpine', 'slim'
        s = re.sub(r'[\d\.]', '', s)
        return s
    
    return normalize_suffix(current_suffix) == normalize_suffix(candidate_suffix)

def get_docker_hub_tags(namespace, image, current_parsed=None, max_pages=5):
    tags = []
    url = f"https://registry.hub.docker.com/v2/repositories/{namespace}/{image}/tags?page_size=100"
    for _ in range(max_pages):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=5) as response:
                data = json.loads(response.read().decode())
                results = data.get('results', [])
                page_tags = [tag['name'] for tag in results if 'name' in tag]
                tags.extend(page_tags)
                url = data.get('next')
                if not url:
                    break
        except Exception:
            break

    # If no candidate flavor tags found in initial pages (e.g. flooded by CI build tags like Loki),
    # try targeted query by major version prefix
    if current_parsed:
        has_match = any(is_same_flavor(current_parsed, t) for t in tags)
        if not has_match and current_parsed[0] >= 0:
            major = current_parsed[0]
            current_tag = current_parsed[5]
            prefix = f"v{major}." if current_tag.startswith('v') else f"{major}."
            filter_url = f"https://registry.hub.docker.com/v2/repositories/{namespace}/{image}/tags?page_size=100&name={prefix}"
            try:
                req = urllib.request.Request(filter_url, headers={'User-Agent': 'Mozilla/5.0'})
                with urllib.request.urlopen(req, timeout=5) as response:
                    data = json.loads(response.read().decode())
                    results = data.get('results', [])
                    tags.extend([tag['name'] for tag in results if 'name' in tag])
            except Exception:
                pass
    return tags

def get_ghcr_tags(image_name, max_pages=15):
    # ghcr.io images can be fetched anonymously by acquiring a token first
    token_url = f"https://ghcr.io/token?scope=repository:{image_name}:pull"
    try:
        req = urllib.request.Request(token_url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=5) as response:
            token_data = json.loads(response.read().decode())
            token = token_data.get('token')
            
        tags = []
        url = f"https://ghcr.io/v2/{image_name}/tags/list?n=1000"
        for _ in range(max_pages):
            req_tags = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0',
                'Authorization': f"Bearer {token}"
            })
            with urllib.request.urlopen(req_tags, timeout=5) as response:
                tags_data = json.loads(response.read().decode())
                page_tags = tags_data.get('tags', [])
                tags.extend(page_tags)
                
                # OCI Distribution API pagination via Link header
                link = response.headers.get('link')
                if not link:
                    break
                m = re.search(r'<([^>]+)>;\s*rel=["\']?next["\']?', link, re.IGNORECASE)
                if not m:
                    break
                next_url = m.group(1)
                if next_url.startswith('/'):
                    url = f"https://ghcr.io{next_url}"
                else:
                    url = next_url
        return tags
    except Exception as e:
        # print(f"Error fetching GHCR tags: {e}", file=sys.stderr)
        return []

def get_quay_tags(image_name, max_pages=5):
    tags = []
    page = 1
    for _ in range(max_pages):
        url = f"https://quay.io/api/v1/repository/{image_name}/tag/?limit=100&page={page}"
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=5) as response:
                data = json.loads(response.read().decode())
                page_tags = [t['name'] for t in data.get('tags', []) if t.get('is_valid', True)]
                tags.extend(page_tags)
                if not data.get('has_additional'):
                    break
                page += 1
        except Exception:
            break
    return tags

def get_latest_version(image_str):
    # Parse image string
    # Pattern 1: registry/namespace/name:tag
    # Pattern 2: namespace/name:tag
    # Pattern 3: name:tag
    parts = image_str.split(':')
    if len(parts) != 2:
        return None, "Invalid format"
    
    full_name, current_tag = parts
    current_parsed = parse_version(current_tag)
    
    name_parts = full_name.split('/')
    
    registry = "docker.io"
    namespace = "library"
    image = ""
    
    if len(name_parts) == 3:
        registry = name_parts[0]
        namespace = name_parts[1]
        image = name_parts[2]
    elif len(name_parts) == 2:
        if '.' in name_parts[0] or ':' in name_parts[0]:
            registry = name_parts[0]
            namespace = ""
            image = name_parts[1]
        else:
            namespace = name_parts[0]
            image = name_parts[1]
    else:
        image = name_parts[0]
        
    tags = []
    if registry == "docker.io":
        tags = get_docker_hub_tags(namespace, image, current_parsed=current_parsed)
    elif registry == "ghcr.io":
        image_name = f"{namespace}/{image}" if namespace else image
        tags = get_ghcr_tags(image_name)
    elif registry == "quay.io":
        image_name = f"{namespace}/{image}" if namespace else image
        tags = get_quay_tags(image_name)
    else:
        return None, f"Unsupported registry ({registry})"
        
    if not tags:
        return None, "No tags found (API error or private repo)"
        
    # Filter and sort tags
    candidates = []
    for t in tags:
        if is_same_flavor(current_parsed, t):
            candidates.append(parse_version(t))
            
    if not candidates:
        return None, "No matching flavor tags found"
        
    # Sort candidates (highest version first)
    candidates.sort(key=version_sort_key, reverse=True)
    
    latest_parsed = candidates[0]
    latest_tag = latest_parsed[5]
    
    # Check if latest version is strictly greater than current version
    is_newer = version_sort_key(latest_parsed) > version_sort_key(current_parsed)
               
    if is_newer:
        return latest_tag, None
    return current_tag, None

def scan_compose_files():
    images = {}
    pattern = re.compile(r'^docker-compose-.*\.yaml$')
    
    # Scan root directory for compose files
    for file in sorted(os.listdir('.')):
        if (not pattern.match(file) and file != 'docker-compose.yaml') or file.endswith('-generated.yaml'):
            continue
        
        try:
            with open(file, 'r', encoding='utf-8') as f:
                content = yaml.safe_load(f)
                if not content or 'services' not in content:
                    continue
                
                for svc_name, svc_data in content['services'].items():
                    if isinstance(svc_data, dict) and 'image' in svc_data:
                        img = svc_data['image']
                        # Ignore images without tags (e.g. locally built ones)
                        if ':' in img and '${' not in img:
                            if img not in images:
                                images[img] = []
                            images[img].append(f"{file} ({svc_name})")
        except Exception as e:
            print(f"⚠️  Error parsing {file}: {e}", file=sys.stderr)
            
    return images

def get_github_tags(owner, repo):
    url = f"https://api.github.com/repos/{owner}/{repo}/tags"
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode())
            return [tag['name'] for tag in data if isinstance(tag, dict) and 'name' in tag]
    except Exception as e:
        return []

def get_latest_plugin_version(module_name, current_tag):
    parts = module_name.split('/')
    if len(parts) < 3 or parts[0] != "github.com":
        return None, f"Unsupported plugin repository ({module_name})"
        
    owner = parts[1]
    repo = parts[2]
    
    tags = get_github_tags(owner, repo)
    if not tags:
        return None, "No tags found or GitHub rate limit exceeded"
        
    current_parsed = parse_version(current_tag)
    current_suffix = current_parsed[4]
    
    candidates = []
    for t in tags:
        candidate_parsed = parse_version(t)
        candidate_suffix = candidate_parsed[4]
        if not is_prerelease(current_suffix) and is_prerelease(candidate_suffix):
            continue
        candidates.append(candidate_parsed)
        
    if not candidates:
        return None, "No compatible tags found"
        
    candidates.sort(key=version_sort_key, reverse=True)
    
    latest_parsed = candidates[0]
    latest_tag = latest_parsed[5]
    
    is_newer = version_sort_key(latest_parsed) > version_sort_key(current_parsed)
               
    if is_newer:
        return latest_tag, None
    return current_tag, None

def scan_traefik_plugins():
    plugins = []
    template_path = 'config/traefik/traefik.yaml.template'
    if not os.path.exists(template_path):
        return plugins
    
    try:
        with open(template_path, 'r', encoding='utf-8') as f:
            raw_content = f.read()
            # Replace bare placeholder lines (no colon) with comments so YAML parser
            # does not fail on generated templates.
            cleaned = re.sub(r'^[A-Z_]+_PLACEHOLDER$', r'# \g<0>', raw_content, flags=re.MULTILINE)
            content = yaml.safe_load(cleaned)
            if content and 'experimental' in content:
                exp = content['experimental']
                if exp and 'plugins' in exp:
                    p_dict = exp['plugins']
                    for name, p_data in p_dict.items():
                        if isinstance(p_data, dict) and 'moduleName' in p_data and 'version' in p_data:
                            plugins.append({
                                'name': name,
                                'module': p_data['moduleName'],
                                'version': p_data['version'],
                                'file': template_path
                            })
    except Exception as e:
        print(f"⚠️  Error parsing {template_path}: {e}", file=sys.stderr)
        
    return plugins

def scan_edge_state():
    """
    Returns the edge (Traefik) update state:
      - 'fallback_image': official-image default declared in docker-compose-edge.yaml
        (the line is a ${TRAEFIK_IMAGE:-default} expression, so the generic compose
        scan skips it — the edge must never be auto-bumped anyway).
      - 'pin': TRAEFIK_VERSION in traefik-build/versions.conf (compiled edge).
      - 'runtime_image': TRAEFIK_IMAGE from .env (what this host actually runs).
    """
    state = {'fallback_image': None, 'pin': None, 'runtime_image': None}
    try:
        with open('docker-compose-edge.yaml', 'r', encoding='utf-8') as f:
            m = re.search(r'image:\s*\$\{TRAEFIK_IMAGE:-(.+?)\}', f.read())
        if m:
            state['fallback_image'] = m.group(1).strip()
    except Exception:
        pass
    if os.path.exists('traefik-build/versions.conf'):
        try:
            with open('traefik-build/versions.conf', 'r', encoding='utf-8') as f:
                m = re.search(r'^TRAEFIK_VERSION=(.+)$', f.read(), flags=re.MULTILINE)
            if m:
                state['pin'] = m.group(1).strip()
        except Exception:
            pass
    if os.path.exists('.env'):
        try:
            with open('.env', 'r', encoding='utf-8') as f:
                m = re.search(r'^TRAEFIK_IMAGE=(.+)$', f.read(), flags=re.MULTILINE)
            if m:
                val = m.group(1).strip().strip('"\'')
                state['runtime_image'] = val or None
        except Exception:
            pass
    return state

def newer_tag(tags, current_tag):
    """
    Returns the newest same-flavor tag in `tags` strictly greater than
    current_tag, or None. Mirrors the flavor/semver rules of get_latest_version.
    """
    current_parsed = parse_version(current_tag)
    candidates = [parse_version(t) for t in tags if is_same_flavor(current_parsed, t)]
    if not candidates:
        return None
    candidates.sort(key=version_sort_key, reverse=True)
    latest_parsed = candidates[0]
    if version_sort_key(latest_parsed) <= version_sort_key(current_parsed):
        return None
    return latest_parsed[5]

def apply_updates(image_updates, plugin_updates):
    if not image_updates and not plugin_updates:
        print("No updates to apply.")
        return
        
    print("\n✍️  Applying updates to configuration files...")
    
    # 1. Update images in compose files
    if image_updates:
        pattern = re.compile(r'^docker-compose-.*\.yaml$')
        compose_files = sorted([f for f in os.listdir('.') if (pattern.match(f) or f == 'docker-compose.yaml') and not f.endswith('-generated.yaml')])
        
        for file in compose_files:
            try:
                with open(file, 'r', encoding='utf-8') as f:
                    content = f.read()
                
                original_content = content
                for old_img, new_img in image_updates.items():
                    escaped_old = re.escape(old_img)
                    img_pattern = re.compile(rf'(image:\s*[\'"]?){escaped_old}([\'"]?)')
                    content = img_pattern.sub(rf'\1{new_img}\2', content)
                
                if content != original_content:
                    atomic_write(file, content, validate_yaml=True)
                    print(f"  ✅ Updated Docker images in {file}")
            except Exception as e:
                print(f"  ❌ Error updating {file}: {e}", file=sys.stderr)
                
    # 2. Update plugins in traefik.yaml.template
    if plugin_updates:
        template_path = 'config/traefik/traefik.yaml.template'
        if os.path.exists(template_path):
            try:
                with open(template_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                
                original_content = content
                for p_mod, (old_ver, new_ver) in plugin_updates.items():
                    escaped_module = re.escape(p_mod)
                    escaped_version = re.escape(old_ver)
                    plugin_pattern = re.compile(
                        rf'(moduleName:\s*[\'"]{escaped_module}[\'"]\s*\n\s*version:\s*[\'"]){escaped_version}([\'"])'
                    )
                    content, n_subs = plugin_pattern.subn(rf'\1{new_ver}\2', content)
                    if n_subs == 0:
                        # A reformatted template would silently skip the bump
                        # and still report success — fail loud instead.
                        print(f"  ❌ Plugin {p_mod}: pattern not found in {template_path} — no update applied.", file=sys.stderr)
                        sys.exit(1)
                    
                if content != original_content:
                    atomic_write(template_path, content, validate_yaml=True)
                    print(f"  ✅ Updated Traefik plugins in {template_path}")
            except Exception as e:
                print(f"  ❌ Error updating {template_path}: {e}", file=sys.stderr)

        # Keep the compiled-edge build pin in sync: the build-traefik workflow
        # gates on versions.conf matching the template's plugin version, so a
        # template-only bump would break CI (build-traefik.yml sync check).
        versions_conf = 'traefik-build/versions.conf'
        if os.path.exists(versions_conf):
            try:
                with open(versions_conf, 'r', encoding='utf-8') as f:
                    conf = f.read()
                m_repo = re.search(r'^PLUGIN_CROWDSEC_REPO=(.+)$', conf, flags=re.MULTILINE)
                conf_repo = m_repo.group(1).strip() if m_repo else None
                new_conf = conf
                for p_mod, (_old_ver, new_ver) in plugin_updates.items():
                    if p_mod == conf_repo:
                        new_conf = re.sub(
                            r'^(PLUGIN_CROWDSEC_VERSION=).*$', rf'\g<1>{new_ver}',
                            new_conf, flags=re.MULTILINE)
                if new_conf != conf:
                    atomic_write(versions_conf, new_conf)
                    print(f"  ✅ Synced PLUGIN_CROWDSEC_VERSION in {versions_conf}")
                    print("     ⚠️  The new plugin ships only after the next build-traefik run:")
                    print("        commit, push, wait for the workflow green, then canary the artifact.")
            except Exception as e:
                print(f"  ❌ Error syncing {versions_conf}: {e}", file=sys.stderr)
                
    print("🎉 All updates applied successfully!")

def main():
    print("🔍 Scanning Compose files for Docker images...")
    images = scan_compose_files()
    
    if not images:
        print("❌ No images found in docker-compose files.")
        sys.exit(1)
        
    print(f"📊 Found {len(images)} unique Docker images. Querying registries in parallel...")
    print("=" * 105)
    print(f"{'IMAGE':<45} | {'CURRENT':<15} | {'LATEST':<15} | {'STATUS':<20}")
    print("=" * 105)
    
    with ThreadPoolExecutor(max_workers=10) as executor:
        image_results = list(executor.map(lambda item: (item[0], item[1], get_latest_version(item[0])), sorted(images.items())))
        
    updates_available = 0
    errors = 0
    image_updates_dict = {}
    plugin_updates_dict = {}
    postgres_updates = []
    
    for img_str, locations, (latest_tag, error) in image_results:
        current_tag = img_str.split(':')[1]
        image_name = img_str.split(':')[0]
        
        display_name = image_name
        if len(display_name) > 43:
            display_name = display_name[:40] + "..."
            
        print(f"{display_name:<45} | {current_tag:<15} | ", end="", flush=True)
        
        if error:
            print(f"{'Unknown':<15} | ⚠️  {error}")
            errors += 1
        elif latest_tag == current_tag:
            print(f"{latest_tag:<15} | 🟢 Up-to-date")
        else:
            if image_name == "postgres" or image_name.endswith("/postgres"):
                print(f"{latest_tag:<15} | ⚠️  Update Available (Migration required)")
                postgres_updates.append((image_name, current_tag, latest_tag))
            else:
                print(f"{latest_tag:<15} | 🔴 Update Available!")
                updates_available += 1
                image_updates_dict[img_str] = f"{image_name}:{latest_tag}"
            
    print("=" * 105)
    print()
    
    print("🔍 Scanning Traefik configuration templates for plugins...")
    plugins = scan_traefik_plugins()
    if plugins:
        print(f"📊 Found {len(plugins)} Traefik plugin(s). Querying GitHub in parallel...")
        print("=" * 105)
        print(f"{'PLUGIN':<45} | {'CURRENT':<15} | {'LATEST':<15} | {'STATUS':<20}")
        print("=" * 105)
        with ThreadPoolExecutor(max_workers=5) as executor:
            plugin_results = list(executor.map(lambda p: (p, get_latest_plugin_version(p['module'], p['version'])), plugins))

        for p, (latest_tag, error) in plugin_results:
            display_name = f"{p['name']} ({p['module']})"
            if len(display_name) > 43:
                display_name = display_name[:40] + "..."
                
            print(f"{display_name:<45} | {p['version']:<15} | ", end="", flush=True)
            
            if error:
                print(f"{'Unknown':<15} | ⚠️  {error}")
                errors += 1
            elif latest_tag == p['version']:
                print(f"{latest_tag:<15} | 🟢 Up-to-date")
            else:
                print(f"{latest_tag:<15} | 🔴 Update Available!")
                updates_available += 1
                plugin_updates_dict[p['module']] = (p['version'], latest_tag)
        print("=" * 105)
        print()

    # Edge (Traefik) state: never auto-applied, guidance-only.
    print("🧱 Scanning the edge (Traefik) update state...")
    edge = scan_edge_state()
    edge_updates = []

    baseline = edge['pin']
    if not baseline and edge['fallback_image'] and ':' in edge['fallback_image']:
        baseline = edge['fallback_image'].split(':')[-1]
    if baseline:
        latest = newer_tag(get_docker_hub_tags("library", "traefik", current_parsed=parse_version(baseline)), baseline)
        if latest and baseline.startswith('v') and not latest.startswith('v'):
            latest = 'v' + latest
        if latest:
            print(f"   upstream Traefik: {baseline} -> 🔴 {latest} available")
            edge_updates.append(("upstream", baseline, latest))
        else:
            print(f"   upstream Traefik {baseline}: 🟢 up-to-date")
    else:
        print("   (no edge version source found — upstream check skipped)")

    runtime = edge['runtime_image']
    if runtime:
        if runtime.startswith('ghcr.io/') and 'traefik-compiled' in runtime and ':' in runtime:
            repo = runtime.split(':')[0][len('ghcr.io/'):]
            cur_tag = runtime.split(':')[1]
            latest = newer_tag(get_ghcr_tags(repo), cur_tag)
            if latest:
                print(f"   compiled artifact (GHCR): {cur_tag} -> 🔴 {latest} available")
                edge_updates.append(("artifact", runtime, latest))
            else:
                print(f"   compiled artifact {runtime}: 🟢 this host runs the latest published build")
        else:
            print(f"   runtime image: {runtime} (not a ghcr.io traefik-compiled artifact — GHCR check skipped)")
    else:
        print("   (no TRAEFIK_IMAGE in .env — this host runs the official compose image)")
    print()

    print(f"✅ Finished check. {updates_available} updates available, {errors} errors/skips."
          + (f" {len(edge_updates)} edge update(s) (guidance below)." if edge_updates else ""))
    
    auto_yes = ('-y' in sys.argv or '--yes' in sys.argv)
    check_only = ('--check-only' in sys.argv or '--dry-run' in sys.argv)
    
    if updates_available > 0 and not check_only:
        print()
        if auto_yes:
            print("🚀 Auto-applying updates (-y / --yes flag detected)...")
            apply_updates(image_updates_dict, plugin_updates_dict)
        else:
            try:
                choice = input("❓ Do you want to update all images and plugins to their latest versions in the configuration files? [y/N]: ").strip().lower()
                if choice in ['y', 'yes']:
                    apply_updates(image_updates_dict, plugin_updates_dict)
                else:
                    print("Update cancelled.")
            except (KeyboardInterrupt, EOFError):
                print("\nUpdate cancelled.")

    if postgres_updates:
        print()
        print("=" * 105)
        print("🐘 POSTGRESQL UPGRADE INSTRUCTIONS:")
        print("=" * 105)
        for _, cur_t, new_t in postgres_updates:
            print(f"  A new PostgreSQL version ({new_t}) is available (current: {cur_t}).")
            print("  ⚠️  PostgreSQL was NOT modified automatically to prevent database corruption.")
            print("  ℹ️  DO NOT manually edit docker-compose-security.yaml before upgrading.")
            print("  ℹ️  The upgrade script must run while the CURRENT database is active; it will automatically:")
            print("      1) Export data (pg_dump) from the running database")
            print("      2) Stop the stack and backup ./data/crowdsec/postgres")
            print("      3) Update docker-compose-security.yaml to the new version")
            print("      4) Start the stack and restore data into the new container")
            print()
            print(f"  👉 To perform the upgrade safely, run:")
            print(f"     make upgrade-postgres VERSION={new_t}")
        print("=" * 105)

    if edge_updates:
        print()
        print("=" * 105)
        print("🧱 EDGE (TRAEFIK) UPDATE GUIDANCE — never auto-applied:")
        print("=" * 105)
        for kind, cur, latest in edge_updates:
            if kind == "upstream":
                print(f"  A new upstream Traefik exists ({cur} -> {latest}).")
                print("  ⚠️  The edge is NOT bumped in compose files: the pin lives in")
                print("      traefik-build/versions.conf and updates follow the full pipeline:")
                print(f"      1) bump TRAEFIK_VERSION to {latest} in traefik-build/versions.conf")
                print("         (policy: CVE-driven or every 2-3 months — not every upstream release)")
                print("      2) commit + push -> wait for the build-traefik workflow green")
                print("         (it smoke-gates and publishes BOTH architectures to GHCR)")
                print(f"      3) canary the CI artifact: CANARY_IMAGE=<ghcr image>:{latest} make canary")
                print("         then: make canary-test && make canary-down")
                print(f"      4) swap: TRAEFIK_IMAGE=<ghcr image>:{latest} in .env -> make start -> make audit")
                print("  ℹ️  Official-image (yaegi) hosts: bump the compose tag instead, then")
                print("      make canary && make canary-test -> make canary-down -> make restart traefik.")
                print("  ℹ️  If the bouncer plugin needs bumping too, this script reports it above")
                print("      and syncs traefik-build/versions.conf on apply.")
                print("  Details: docs/CANARY.md §2.2 and traefik-build/README.md.")
            else:  # artifact — cur is the full runtime image string
                new_image = cur.rsplit(':', 1)[0] + ':' + latest
                print(f"  A newer compiled-edge artifact is published: {cur} -> {latest}.")
                print("  👉 Validate it on the canary first:")
                print(f"     CANARY_IMAGE={new_image} make canary && make canary-test && make canary-down")
                print("  👉 Then swap: set TRAEFIK_IMAGE in .env and apply:")
                print(f"     TRAEFIK_IMAGE={new_image}  (in .env) -> make start && make audit")
                print("  ⚠️  On RE-swaps of an existing local tag, 'docker pull' the image first —")
                print("      compose never re-pulls an existing local tag (docs/CANARY.md §2.2).")
        print("=" * 105)

if __name__ == "__main__":
    main()
