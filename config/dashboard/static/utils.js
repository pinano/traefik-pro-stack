/* 
 * Shared Utility Functions
 * Automatically extracted from dashboard scripts
 */

/** Calculate the root domain from a full domain string */
function getRootDomain(domain) {
    if (!domain) return '';
    const parts = domain.split('.');
    if (parts.length < 2) return domain;
    return parts.slice(-2).join('.');
}

/** Escape user/server-supplied strings before injecting them via innerHTML. */
function escapeHtml(str) {
    if (str == null) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

/** Escape a single CSV field per RFC 4180 (quote if it contains , " or newline). */
function csvEscape(value) {
    const str = String(value == null ? '' : value);
    return /[",\r\n]/.test(str) ? '"' + str.replace(/"/g, '""') + '"' : str;
}

/** Show a toast notification */
function showToast(message, type = 'info', persistent = false, details = []) {
    const toast = document.getElementById('toast');
    if (!toast) return;

    let content = '';

    if (persistent) {
        content += `
            <div class="toast-header">
                <span>Notification</span>
                <button class="toast-close" title="Dismiss">&times;</button>
            </div>`;
    }

    content += `<div class="toast-body">${escapeHtml(message)}`;

    if (details.length > 0) {
        content += `<ul class="error-list">`;
        details.forEach(detail => {
            content += `<li>${escapeHtml(detail)}</li>`;
        });
        content += `</ul>`;
    }

    content += `</div>`;

    toast.innerHTML = content;
    toast.className = `toast show alert-${type}`;

    const closeBtn = toast.querySelector('.toast-close');
    if (closeBtn) {
        closeBtn.onclick = () => toast.classList.remove('show');
    }

    if (!persistent) {
        setTimeout(() => toast.classList.remove('show'), 4000);
    }
}

/** Await response.json() without throwing on non-JSON bodies (HTML error
 * pages from a restarting dashboard, empty 502 responses, ...). */
async function parseJsonSafe(response) {
    try {
        return await response.json();
    } catch {
        return null;
    }
}

/** Human-readable message for an API error status. */
function httpErrorMessage(response, fallback) {
    if (response.status === 401) return 'Session expired. Please reload the page and sign in again.';
    if (response.status === 403) return 'Security token expired (403). Please reload the page and try again.';
    if (response.status === 429) return 'Rate limit exceeded (429). Please wait a few seconds and retry.';
    return fallback || `Server returned HTTP ${response.status}.`;
}

/** Shared handler for save-action failures where the request provably was
 * NOT applied: an expired session/token (401/403 — persistent toast, no
 * silent retry will fix it) or a dashboard that is restarting (502-504,
 * answers HTML instead of JSON — transient, auto-dismissed). Returns true
 * when the response was handled. */
function showSaveFailureToast(response) {
    if (response.status === 401 || response.status === 403) {
        showToast(httpErrorMessage(response), 'danger', true);
        return true;
    }
    if (response.status >= 502 && response.status <= 504) {
        showToast('Dashboard is restarting — changes were not applied. Please retry in a few seconds.', 'danger');
        return true;
    }
    return false;
}

/** Expired-session probe: when a tab regains focus, verify the session at
 * most every 30s so the user learns about an expired session before editing.
 * utils.js is not included on the login page, but guard the path anyway. */
let lastAuthCheckAt = 0;
document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') return;
    if (window.location.pathname.startsWith('/login')) return;
    const now = Date.now();
    if (now - lastAuthCheckAt < 30000) return;
    lastAuthCheckAt = now;
    fetch('/auth-check', { credentials: 'same-origin' })
        .then(resp => {
            if (resp.status === 401) {
                showToast('Session expired. Please reload the page and sign in again.', 'danger', true);
            }
        })
        .catch(() => { /* unreachable or offline: nothing to do */ });
});

/** Sanitize domain payload for API */
function getCleanPayload(domainObj) {
    return {
        domain: (domainObj.domain || '').trim().toLowerCase(),
        redirection: (domainObj.redirection || '').trim().toLowerCase(),
        service_name: (domainObj.service_name || '').trim(),
        anubis_subdomain: (domainObj.anubis_subdomain || '').trim().toLowerCase(),
        rate: (domainObj.rate || '').trim(),
        burst: (domainObj.burst || '').trim(),
        concurrency: (domainObj.concurrency || '').trim(),
        enabled: !!domainObj.enabled
    };
}

/** Close the help modal */
function closeHelp() {
    const helpModal = document.getElementById('help-modal');
    if (helpModal) {
        helpModal.classList.remove('show');
    }
}

/** Generic SSE stream launcher — used for both Soft Restart and Hot Reload.
 *
 * POST-based (audit M9): EventSource is GET-only, which made destructive
 * endpoints (stack restart, config apply) reachable via plain URL — logged in
 * access logs and CSRF-prone. The stream is consumed with fetch + a
 * ReadableStream reader instead, sending the CSRF token via header.
 */
function initiateStream(streamUrl, modalTitle, successMsg) {
    const restartModalTitle = document.getElementById('restart-modal-title');
    const restartModal = document.getElementById('restart-modal');
    const logContainer = document.getElementById('log-container');
    const closeModalBtn = document.getElementById('close-modal-btn');
    const deployNotification = document.getElementById('deploy-notification');
    const deployBtn = document.getElementById('deploy-btn');
    const deployBanner = document.getElementById('deploy-needed-banner');

    if (restartModalTitle) restartModalTitle.textContent = modalTitle;
    if (restartModal) restartModal.classList.add('show');
    if (logContainer) logContainer.textContent = 'Connecting...\n';
    if (closeModalBtn) closeModalBtn.style.display = 'none';

    // Hide notifications
    if (deployNotification) {
        deployNotification.classList.remove('show');
        deployNotification.classList.remove('is-restart');
    }
    document.body.classList.remove('has-notification');

    if (deployBtn) {
        deployBtn.classList.remove('btn-deploy-needed');
        deployBtn.classList.remove('is-restart');
        deployBtn.disabled = true;
        deployBtn.title = "Deployment in progress...";
    }

    if (deployBanner) {
        deployBanner.classList.remove('show');
    }

    if (typeof updateNotificationPadding === 'function') {
        updateNotificationPadding();
    }

    let finished = false;

    const onStreamError = () => {
        if (finished) return; // Normal end of stream already handled
        if (logContainer) logContainer.textContent += '\n\n🔄 Connection closed. This is expected as Traefik reloads the new configuration.\n✅ The stack should be up in a few seconds.';
        if (closeModalBtn) closeModalBtn.style.display = 'block';
    };

    const handleData = (line) => {
        if (!logContainer) return;
        if (logContainer.textContent === 'Connecting...\n') {
            logContainer.textContent = '';
        }

        if (line.trim() === '[Process finished with code 0]') {
            logContainer.textContent += `\n${successMsg}\n`;
            if (closeModalBtn) closeModalBtn.style.display = 'block';
            finished = true;
        } else if (line.includes('[Process finished with code')) {
            logContainer.textContent += `\n❌ ${line}\n`;
            if (closeModalBtn) closeModalBtn.style.display = 'block';
            if (deployBtn) deployBtn.disabled = false;
            finished = true;
        } else {
            logContainer.textContent += line + '\n';
            if (logContainer.parentElement) {
                logContainer.parentElement.scrollTop = logContainer.parentElement.scrollHeight;
            }
        }
    };

    // csrfToken is a global const rendered in each page's inline script.
    const csrfTokenValue = (typeof csrfToken !== 'undefined') ? csrfToken : '';

    fetch(streamUrl, {
        method: 'POST',
        headers: { 'X-CSRFToken': csrfTokenValue },
        credentials: 'same-origin'
    })
    .then(response => {
        if (response.status === 401 || response.status === 403) {
            // Expired session/CSRF: explain it in the stream window instead
            // of the generic "connection closed" reassurance.
            finished = true;
            if (logContainer) logContainer.textContent += `\n🔒 ${httpErrorMessage(response)}\n`;
            showToast(httpErrorMessage(response), 'danger', true);
            if (closeModalBtn) closeModalBtn.style.display = 'block';
            return;
        }
        if (response.status >= 502 && response.status <= 504) {
            // The dashboard is restarting behind the edge: the stream will
            // not start now, but the operation may be retried safely.
            finished = true;
            if (logContainer) logContainer.textContent += '\n⏳ Dashboard is restarting — the request did not run. Please retry in a few seconds.\n';
            if (closeModalBtn) closeModalBtn.style.display = 'block';
            return;
        }
        if (!response.ok || !response.body) {
            throw new Error('Stream request failed: ' + response.status);
        }
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';

        const pump = ({ value, done }) => {
            if (done) {
                onStreamError();
                return;
            }
            buffer += decoder.decode(value, { stream: true });
            const frames = buffer.split('\n\n');
            buffer = frames.pop();
            frames.forEach((frame) => {
                frame.split('\n').forEach((raw) => {
                    if (raw.startsWith('data: ')) {
                        handleData(raw.slice(6));
                    } else if (raw.startsWith('data:')) {
                        handleData(raw.slice(5));
                    }
                });
            });
            reader.read().then(pump);
        };

        reader.read().then(pump);
    })
    .catch(onStreamError);
}

/**
 * Shared: Initialize sticky header behavior on scroll.
 * Used by domains.html, certs.html, captchas.html.
 */
function initStickyHeader() {
    const header = document.querySelector('header');
    if (!header) return;

    const headerSpacer = document.createElement('div');
    headerSpacer.className = 'header-spacer';
    header.after(headerSpacer);

    window.addEventListener('scroll', () => {
        if (window.innerWidth > 768) {
            const stickyThreshold = 50;
            if (window.scrollY > stickyThreshold) {
                header.classList.add('header-scrolled');
                headerSpacer.style.display = 'block';
                headerSpacer.style.height = header.offsetHeight + 'px';
            } else {
                header.classList.remove('header-scrolled');
                headerSpacer.style.display = 'none';
            }
        } else {
            header.classList.remove('header-scrolled');
            headerSpacer.style.display = 'none';
        }
    });
}

/**
 * Shared: Initialize help modal open/close handlers.
 * Expects #help-btn, #help-modal, #close-help-btn, #close-help-footer-btn in the DOM.
 */
function initHelpModal() {
    const helpBtn = document.getElementById('help-btn');
    const helpModal = document.getElementById('help-modal');
    const closeHelpBtn = document.getElementById('close-help-btn');
    const closeHelpFooterBtn = document.getElementById('close-help-footer-btn');

    if (helpBtn && helpModal) {
        helpBtn.addEventListener('click', () => {
            helpModal.classList.add('show');
        });
        const closeHelpFn = () => helpModal.classList.remove('show');
        if (closeHelpBtn) closeHelpBtn.addEventListener('click', closeHelpFn);
        if (closeHelpFooterBtn) closeHelpFooterBtn.addEventListener('click', closeHelpFn);
    }
}

/**
 * Shared: Check for version updates and update the footer badge.
 * Expects #current-version and #update-badge in the DOM.
 * @param {string} currentVersion - The current app version string.
 */
function initVersionCheck(currentVersion) {
    if (!currentVersion || currentVersion === 'Unknown') return;
    const cacheBuster = new Date().getTime();
    fetch(`https://raw.githubusercontent.com/pinano/traefik-pro-stack/main/VERSION?t=${cacheBuster}`, { cache: "no-store" })
        .then(response => response.ok ? response.text() : Promise.reject("Fetch failed"))
        .then(latest => {
            const latestVersion = latest.trim();
            const badge = document.getElementById('update-badge');
            if (badge && latestVersion && latestVersion !== currentVersion) {
                badge.innerHTML = `<span class="update-badge-warning">(Update available: ${latestVersion} - <a href="https://github.com/pinano/traefik-pro-stack/blob/main/CHANGELOG.md" target="_blank">changelog</a>)</span>`;
            } else if (badge && latestVersion === currentVersion) {
                badge.innerHTML = `<span class="update-badge-latest">(Latest)</span>`;
            }
        })
        .catch(e => console.log("Could not check for updates."));
}

