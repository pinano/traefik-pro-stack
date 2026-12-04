import os
import shutil
import subprocess
import tempfile
from pathlib import Path

SCRIPT_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'scripts', 'validate-env.py'))

def test_validate_env_sync(tmp_path):
    """
    Tests that validate-env.py correctly synchronizes .env with .env.dist
    """
    env_dist = tmp_path / '.env.dist'
    env_file = tmp_path / '.env'
    
    # 1. Create a mock .env.dist with new variables
    env_dist.write_text(
        "# Global Settings\n"
        "DOMAIN=example.com\n"
        "NEW_VAR=default_value\n"
        "export EXPORTED_VAR=true\n"
    )
    
    # 2. Create a mock .env missing the new variables but with custom ones
    env_file.write_text(
        "DOMAIN=mydomain.com\n"
        "CUSTOM_VAR=my_custom_value\n"
    )
    
    # Run the sync command
    result = subprocess.run(
        ['python3', SCRIPT_PATH, '--sync'],
        cwd=str(tmp_path),
        capture_output=True,
        text=True
    )
    
    assert result.returncode == 0, f"Sync failed: {result.stderr}"
    
    # Check the resulting .env
    content = env_file.read_text()
    
    # Existing variable should NOT be overwritten
    assert "DOMAIN=mydomain.com" in content
    assert "DOMAIN=example.com" not in content
    
    # New variables should be added
    assert "NEW_VAR=default_value" in content
    assert "export EXPORTED_VAR=true" in content
    
    # Custom variable should be preserved
    assert "CUSTOM_VAR=my_custom_value" in content
    
    # Backup should be created with 0600 permissions
    backup_file = tmp_path / '.env.bak'
    assert backup_file.exists()
    assert (backup_file.stat().st_mode & 0o777) == 0o600
    assert (env_file.stat().st_mode & 0o777) == 0o600


def test_validate_env_missing_keys(tmp_path):
    """
    Tests that validate-env.py fails if keys are missing and sync is not used.
    """
    env_dist = tmp_path / '.env.dist'
    env_file = tmp_path / '.env'
    
    env_dist.write_text("DOMAIN=example.com\nMISSING_KEY=123\n")
    env_file.write_text("DOMAIN=example.com\n")
    
    result = subprocess.run(
        ['python3', SCRIPT_PATH],
        cwd=str(tmp_path),
        capture_output=True,
        text=True
    )
    
    assert result.returncode == 1, "Script should have failed due to missing keys"
    assert "MISSING_KEY" in result.stdout


def test_env_sync_host_uid_gid_inplace_no_sed_i(tmp_path):
    """
    Ensures 01-env-sync.sh avoids GNU-only `sed -i` (which breaks on macOS BSD sed)
    and updates HOST_UID/HOST_GID in-place without changing .env's inode.
    """
    sync_script = Path(__file__).resolve().parents[2] / 'scripts' / 'init.d' / '01-env-sync.sh'
    script_text = sync_script.read_text(encoding='utf-8')
    assert 'sed -i' not in script_text

    start = script_text.index('if [ "${HOST_UID:-}" != "$CURRENT_UID" ]')
    end = script_text.index('\n# =============================================================================\n# VALIDATION:', start)
    snippet = script_text[start:end]

    env_file = tmp_path / '.env'
    env_file.write_text('SECRET_KEY=abc&def/123\nHOST_UID=1000\n', encoding='utf-8')
    inode_before = env_file.stat().st_ino

    cmd = (
        f'ENV_FILE="{env_file}"\n'
        'CURRENT_UID=501\n'
        'CURRENT_GID=20\n'
        'HOST_UID=1000\n'
        'HOST_GID=""\n'
        + snippet
    )
    res = subprocess.run(['bash', '-e', '-c', cmd], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert env_file.stat().st_ino == inode_before

    updated = env_file.read_text(encoding='utf-8')
    assert 'SECRET_KEY=abc&def/123' in updated
    assert updated.count('HOST_UID=') == 1
    assert 'HOST_UID=501' in updated
    assert updated.count('HOST_GID=') == 1
    assert 'HOST_GID=20' in updated
