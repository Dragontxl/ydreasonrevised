import urllib.request, urllib.error, json, base64, subprocess, os

token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GITHUB_PAT') or ''
if not token:
    raise SystemExit('缺少环境变量 GITHUB_TOKEN')
repo = 'Dragontxl/ydreasonrevised'
cwd = os.path.dirname(os.path.abspath(__file__))

def api(method, path, data=None):
    url = f'https://api.github.com{path}'
    body = json.dumps(data).encode() if data else None
    req = urllib.request.Request(url, data=body, headers={
        'Authorization': f'token {token}',
        'Accept': 'application/vnd.github.v3+json',
        'Content-Type': 'application/json'
    }, method=method)
    try:
        resp = urllib.request.urlopen(req)
        return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        print(f'API Error {e.code}: {e.read().decode()}')
        raise

# 1. Get remote HEAD
remote = api('GET', f'/repos/{repo}/git/refs/heads/main')
base_sha = remote['object']['sha']
print(f'Remote base: {base_sha[:12]}')

# 2. Get the base tree
base_commit = api('GET', f'/repos/{repo}/git/commits/{base_sha}')
base_tree = base_commit['tree']['sha']
print(f'Base tree: {base_tree[:12]}')

# 3. Get all local files that differ
result = subprocess.run(['git', 'diff', '--name-only', 'origin/main..HEAD'],
    capture_output=True, text=True, cwd=cwd)
changed_files = [f for f in result.stdout.strip().split('\n') if f]
print(f'Changed files: {changed_files}')

# 4. Create blobs for changed files
change_items = []
for filepath in changed_files:
    local_path = os.path.join(cwd, filepath)
    with open(local_path, 'rb') as f:
        content = f.read()
    blob = api('POST', f'/repos/{repo}/git/blobs', {
        'content': base64.b64encode(content).decode(),
        'encoding': 'base64'
    })
    change_items.append({
        'path': filepath,
        'mode': '100644',
        'type': 'blob',
        'sha': blob['sha']
    })
    print(f'  Blob: {filepath} -> {blob["sha"][:12]}')

# 5. Create tree
new_tree = api('POST', f'/repos/{repo}/git/trees', {
    'tree': change_items,
    'base_tree': base_tree
})
print(f'New tree: {new_tree["sha"][:12]}')

# 6. Get commit message
commit_msg = subprocess.run(
    ['git', 'log', '--oneline', '-1', '--format=%B'],
    capture_output=True, text=True, cwd=cwd).stdout.strip()

# 7. Create commit
new_commit = api('POST', f'/repos/{repo}/git/commits', {
    'message': commit_msg,
    'tree': new_tree['sha'],
    'parents': [base_sha]
})
print(f'New commit: {new_commit["sha"][:12]}')

# 8. Update ref
result = api('PATCH', f'/repos/{repo}/git/refs/heads/main', {
    'sha': new_commit['sha'],
    'force': True
})
print(f'Updated ref: {result.get("object", {}).get("sha", "")[:12]}')
print('Done!')
