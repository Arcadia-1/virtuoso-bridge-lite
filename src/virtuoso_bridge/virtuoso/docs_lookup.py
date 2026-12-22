"""Lookups in the installed Cadence documentation.

``VirtuosoClient`` inherits these methods: SKILL function search, More Info
pages, and full-text documentation search. They read files on the GUI host over
SSH (or locally) and ask a running Virtuoso only where its installation is.
"""

from __future__ import annotations

import logging
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from virtuoso_bridge import daemon_auth
from virtuoso_bridge.models import ExecutionStatus

if TYPE_CHECKING:
    from virtuoso_bridge.virtuoso.basic.bridge import VirtuosoClient

logger = logging.getLogger(__name__)

# A running Virtuoso is asked for its install root only when SSH discovery finds
# nothing, and never waits long for it.
_INSTALL_ROOT_QUERY_TIMEOUT = 5.0
_UNSET: Any = object()


def install_root_from_skill_output(output: str | None) -> str | None:
    """The absolute path printed for ``cdsGetInstPath()``, or None."""
    from virtuoso_bridge.virtuoso.skill_output import parse_skill_str_list

    try:
        values = parse_skill_str_list(output or "")
    except ValueError:
        return None
    if len(values) != 1:
        return None
    path = values[0].strip().rstrip("/")
    if not path.startswith("/") or any(ch in path for ch in "\r\n\0"):
        return None
    return path


def open_docs_client(
    client_class: type[VirtuosoClient], profile: str | None, *, log_to_ciw: bool = True,
) -> VirtuosoClient:
    """Client for documentation lookups that does not touch the CIW.

    ``VirtuosoClient.from_env()`` also asks a running daemon to prove its
    owner through the CIW, so documentation lookups failed whenever the CIW
    was busy or blocked by a dialog. A running daemon is consulted only as a
    fallback, when SSH discovery finds no documentation at all.
    """
    from virtuoso_bridge.transport.tunnel import SSHClient

    ssh = SSHClient.from_env(keep_remote_files=True, profile=profile)
    client = client_class(host="127.0.0.1", port=ssh.port, tunnel=ssh, log_to_ciw=log_to_ciw)
    client._install_root_probe = lambda: _running_daemon_install_root(client_class, profile)
    return client


def _running_daemon_install_root(
    client_class: type[VirtuosoClient], profile: str | None,
) -> str | None:
    """Install root reported by an already running bridge daemon, or None.

    Documentation fallback for sites whose non-interactive shells cannot find
    Virtuoso (tools only behind site wrapper commands). Only an existing
    tunnel is reused, through the normal authenticated and identity-checked
    client; nothing is started, restarted or deployed. Any failure (no
    tunnel, busy or blocked CIW, failed checks) means "no fallback".
    """
    from virtuoso_bridge.transport.tunnel import SSHClient

    client = None
    try:
        if not SSHClient.is_running(profile):
            return None
        client = client_class.from_env(
            profile=profile,
            timeout=int(_INSTALL_ROOT_QUERY_TIMEOUT),
            log_to_ciw=False,
        )
        return client._query_install_root()
    except Exception:  # noqa: BLE001 - a fallback must not fail the lookup
        return None
    finally:
        if client is not None:
            client.close()


class DocsLookup:
    """Documentation methods of :class:`VirtuosoClient`."""

    # A callable returning the install root of a running Virtuoso, consulted
    # when SSH discovery finds nothing; see _fallback_install_root().
    _install_root_probe: Callable[[], str | None] | None = None
    _fallback_install_root_value: Any = _UNSET

    def _query_install_root(self, timeout: float = _INSTALL_ROOT_QUERY_TIMEOUT) -> str | None:
        """Cadence install root reported by the connected Virtuoso, or None.

        Sends one read-only ``cdsGetInstPath()`` and never retries it. It is
        not sent while the daemon's handshake reports a busy or stuck IPC
        lane, so a documentation lookup does not queue behind a blocked CIW.
        """
        try:
            caps = self._ensure_daemon_capabilities(time.monotonic() + timeout, refresh=True)
        except (daemon_auth.DaemonAuthError, OSError):
            return None
        lane = caps.get("lane")
        if isinstance(lane, dict) and lane.get("state") not in (None, "idle"):
            return None
        result = self.execute_skill("cdsGetInstPath()", timeout=timeout, retry_connect=False)
        if result.status != ExecutionStatus.SUCCESS:
            return None
        return install_root_from_skill_output(result.output)

    def _fallback_install_root(self) -> str | None:
        """Install root from a running Virtuoso when SSH discovery found nothing.

        Uses the injected probe (the CLI's documentation client reuses an
        already running tunnel), else this client's own daemon connection
        when it already holds a daemon token. Nothing is started or deployed;
        any failure means no fallback. The answer is kept for this client.
        """
        if self._fallback_install_root_value is not _UNSET:
            return self._fallback_install_root_value
        probe = self._install_root_probe
        if probe is None and self._daemon_token:
            probe = self._query_install_root
        value: str | None = None
        if probe is not None:
            try:
                value = probe()
            except Exception as exc:  # noqa: BLE001 - a fallback must not fail the lookup
                logger.debug("docs: running Virtuoso did not report its install root: %s", exc)
                value = None
        if value:
            logger.info("docs: using install root %s reported by the running Virtuoso", value)
        self._fallback_install_root_value = value or None
        return self._fallback_install_root_value

    def _discover_remote_finder_root(self, runner) -> Path | None:
        """``doc/finder/SKILL`` on the documentation host, or None."""
        from virtuoso_bridge.virtuoso.skill_finder import SKILLFinder

        profile = getattr(self._tunnel, "_profile", None) if self._tunnel else None
        finder_root = SKILLFinder().discover(remote_runner=runner, profile=profile)
        if finder_root is not None:
            return finder_root
        install_root = self._fallback_install_root()
        if install_root is None:
            return None
        try:
            return SKILLFinder().discover_from_install_root(runner, install_root)
        except Exception as exc:  # noqa: BLE001
            logger.debug("docs: SKILL Finder lookup under %s failed: %s", install_root, exc)
            return None

    def _discover_remote_doc_roots(self, runner) -> list[str]:
        """Cadence doc roots on the documentation host (empty when none)."""
        from virtuoso_bridge.virtuoso.docs_search import (
            discover_remote_doc_roots,
            doc_roots_from_install_root,
        )

        profile = getattr(self._tunnel, "_profile", None) if self._tunnel else None
        roots = discover_remote_doc_roots(runner, profile=profile)
        if roots:
            return roots
        install_root = self._fallback_install_root()
        if install_root is None:
            return []
        try:
            return doc_roots_from_install_root(runner, install_root)
        except Exception as exc:  # noqa: BLE001
            logger.debug("docs: doc root check under %s failed: %s", install_root, exc)
            return []

    def _finder_root(self, runner, *, missing_ok: bool) -> Path | None:
        """``doc/finder/SKILL`` on the documentation host or this machine."""
        from virtuoso_bridge.virtuoso.skill_finder import (
            SKILLFinder,
            SKILLFinderNotFoundError,
        )

        if runner is not None:
            root, where = self._discover_remote_finder_root(runner), self._skill_finder_cache_host()
        else:
            root, where = SKILLFinder().discover(remote_runner=None), "this machine"
        if root is None:
            message = f"no SKILL Finder data (doc/finder/SKILL) found on {where}"
            if not missing_ok:
                raise SKILLFinderNotFoundError(message)
            logger.warning(message)
        return root

    def _finder_cache(self, cache_dir: str | Path | None) -> Path:
        """Our own folder for downloaded data.

        A refresh replaces the whole folder, and *cache_dir* may already hold
        the caller's files, so it is always a subdirectory.
        """
        from virtuoso_bridge.runtime_paths import cache_dir as runtime_cache_dir

        root = (
            Path(cache_dir).expanduser().resolve() / "skill_finder"
            if cache_dir
            else runtime_cache_dir("skill_finder")
        )
        return root / self._skill_finder_cache_host()

    @staticmethod
    def _fetch(
        runner, remote: str, local: Path, *, what: str, missing_ok: bool,
        recursive: bool = False, timeout: int = 30,
    ) -> bool:
        """Download *remote*; on failure return False, or raise if not *missing_ok*.

        The transfer replaces *local* only once it is complete.
        """
        logger.info("docs: downloading %s", remote)
        try:
            local.parent.mkdir(parents=True, exist_ok=True)
            result = runner.download(remote, local, recursive=recursive, timeout=timeout)
            if result.returncode != 0:
                raise RuntimeError(result.stderr.strip() or "transfer failed")
        except Exception as exc:
            logger.warning("docs: could not download %s: %s", what, exc)
            if not missing_ok:
                raise RuntimeError(f"could not download {what}: {exc}") from exc
            return False
        return True

    def find_skill(
        self,
        query: str,
        *,
        mode: str = "fuzzy",
        limit: int = 50,
        include_desc: bool = False,
        source_dir: str | Path | None = None,
        cache_dir: str | Path | None = None,
        missing_ok: bool = True,
    ) -> list[dict]:
        """Search SKILL API documentation by name.

        On first call (or when *source_dir* is not provided), discovers
        the SKILL Finder directory on the GUI/documentation host by walking
        up from
        the ``virtuoso`` binary to ``doc/finder/SKILL``.  When that finds
        nothing and a bridge daemon is already reachable, the install root
        the running Virtuoso reports (``cdsGetInstPath()``) is used instead.
        The directory is
        cached locally in *cache_dir* (default:
        the user cache directory under ``skill_finder/<host>`` so subsequent
        calls are fast without additional network traffic.

        Parameters
        ----------
        query : str
            Search string (function name, or substring/prefix/suffix/regex
            depending on *mode*).
        mode : str
            Search mode — one of:

            - ``fuzzy`` (default) — case-insensitive substring match
            - ``prefix`` — name starts with *query*
            - ``suffix`` — name ends with *query*
            - ``exact`` — exact name match
            - ``regex`` — Python regular expression match

        limit : int
            Maximum results to return (default 50).
        include_desc : bool
            Also search in the description field (default: False).
        source_dir : str | Path | None
            Override the SKILL Finder source directory.  If None, the
            directory is auto-discovered on the remote server.
        cache_dir : str | Path | None
            Where to keep downloaded .fnd files, in ``skill_finder/<host>``
            below it; other files there are left alone.  If None, the user
            cache directory is used.
        missing_ok : bool
            When False, raise :class:`SKILLFinderNotFoundError` if no SKILL
            Finder data can be located, and ``RuntimeError`` if it cannot be
            downloaded, instead of returning ``[]`` as for a query without
            matches.

        Returns
        -------
        list[dict]
            List of matching entries, each a dict with keys:
            ``name``, ``syntax``, ``description``, ``source_file``.
        """
        from virtuoso_bridge.virtuoso.docs_search import to_remote_posix
        from virtuoso_bridge.virtuoso.skill_finder import SKILLFinder

        runner = None if source_dir else self.docs_runner
        finder_root = (
            Path(source_dir) if source_dir else self._finder_root(runner, missing_ok=missing_ok)
        )
        if finder_root is None:
            return []
        if runner is not None:
            # Remote paths must stay POSIX even on a Windows client, where
            # Path("/opt/cadence/...") would stringify with backslashes.
            remote_root = to_remote_posix(finder_root)
            finder_root = self._finder_cache(cache_dir)
            marker = finder_root / ".source_dir"
            if not marker.exists() or marker.read_text().strip() != remote_root:
                if not self._fetch(
                    runner, remote_root, finder_root, what="the SKILL Finder data",
                    missing_ok=missing_ok, recursive=True, timeout=120,
                ):
                    return []
                marker.write_text(remote_root)

        finder = SKILLFinder()
        finder.source_dir = finder_root
        try:
            finder.load(finder_root)
        except Exception as exc:
            logger.warning("find_skill: failed to load .fnd files — %s", exc)
            return []
        results = finder.search(query, mode=mode, limit=limit, include_desc=include_desc)
        return [e.to_dict() for e in results]

    def get_skill_more_info(
        self,
        func_name: str,
        *,
        source_dir: str | Path | None = None,
        cache_dir: str | Path | None = None,
        missing_ok: bool = True,
    ) -> dict | None:
        """Get More Info documentation for a specific SKILL function.

        The More Info system consists of a ``api_more_info.tgf`` index
        and associated HTML files containing detailed function documentation.

        On first call, the index and referenced HTML files are downloaded
        to a local cache.  Subsequent calls use the cache.

        Parameters
        ----------
        func_name : str
            Name of the SKILL function to look up.
        source_dir : str | Path | None
            Override the doc root directory (parent of ``api_more_info/``).
            If None, auto-discovered on the GUI/documentation host.
        cache_dir : str | Path | None
            Where to keep downloaded pages, in ``skill_finder/<host>`` below
            it; other files there are left alone.  If None, the user cache
            directory is used.
        missing_ok : bool
            When False, raise :class:`SKILLFinderNotFoundError` if the doc
            root cannot be located, and ``RuntimeError`` if a page cannot be
            downloaded, instead of returning None as for a function without
            a More Info entry.

        Returns
        -------
        dict or None
            Dict with keys: ``func_name``, ``file_path``, ``topic``,
            ``raw_html``, ``plain_text``.  Returns None if the function
            has no More Info entry.
        """
        from virtuoso_bridge.virtuoso.docs_search import to_remote_posix
        from virtuoso_bridge.virtuoso.skill_finder.more_info import (
            extract_topic_from_html,
            html_to_plain_text,
            parse_tgf_index,
            resolve_doc_path,
        )

        runner = self.docs_runner
        if source_dir:
            doc_root = Path(source_dir)
        else:
            finder_root = self._finder_root(runner, missing_ok=missing_ok)
            if finder_root is None:
                return None
            doc_root = finder_root.parent.parent

        remote_doc_root = to_remote_posix(doc_root)
        cache = self._finder_cache(cache_dir) / "more_info"
        if runner is None:
            tgf_path = doc_root / "api_more_info" / "api_more_info.tgf"
        else:
            tgf_path = cache / "api_more_info.tgf"
            remote_tgf = f"{remote_doc_root}/api_more_info/api_more_info.tgf"
            marker = cache / ".source_dir"
            same_source = marker.exists() and marker.read_text().strip() == remote_tgf
            if not same_source and cache.exists():
                # Cached pages come from another Cadence release, or are untagged.
                shutil.rmtree(cache)
            if not same_source or not tgf_path.exists():
                if not self._fetch(
                    runner, remote_tgf, tgf_path, what="the More Info index", missing_ok=missing_ok,
                ):
                    return None
                marker.write_text(remote_tgf)

        # OCEAN and ViVA functions are indexed with a suffix, e.g. ocnPrint_OCEAN.
        entries = parse_tgf_index(tgf_path)
        name = func_name.lower()
        entry = next(
            (entries[key] for key in (name, f"{name}_ocean", f"{name}_viva_skill") if key in entries),
            None,
        )
        if entry is None:
            return None

        if runner is None:
            page = resolve_doc_path(tgf_path, entry.file_path)
        else:
            relative = entry.file_path.lstrip("$")  # e.g. "abstract/abstract_skill.html"
            page = cache / relative
            if not page.exists() and not self._fetch(
                runner, f"{remote_doc_root}/{relative}", page, what="the More Info page",
                missing_ok=missing_ok,
            ):
                return None
        try:
            html = page.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        # Without a topic the whole page is about this function.
        raw_html = extract_topic_from_html(html, entry.topic) if entry.topic else html
        if raw_html is None:
            return None
        return {
            "func_name": entry.func_name,
            "file_path": entry.file_path,
            "topic": entry.topic,
            "raw_html": raw_html,
            "plain_text": html_to_plain_text(raw_html),
        }

    @staticmethod
    def _local_doc_roots() -> list[Path]:
        from virtuoso_bridge.virtuoso.docs_search import resolve_doc_roots
        from virtuoso_bridge.virtuoso.skill_finder import SKILLFinder

        roots = resolve_doc_roots()
        if not roots:
            finder_root = SKILLFinder().discover(remote_runner=None)
            if finder_root is not None:
                roots = [finder_root.parent.parent.resolve()]
        return roots

    def search_docs(
        self,
        query: str,
        *,
        limit: int = 10,
        doc_roots: list[str | Path] | None = None,
        cache_dir: str | Path | None = None,
        rebuild_index: bool = False,
        progress: Callable[[str], None] | None = None,
    ) -> dict[str, object]:
        """Search installed Cadence documentation.

        In SSH mode this discovers documentation roots on the remote Cadence
        installation, builds a local SQLite index from remote metadata, and
        reuses that index for later queries. In local mode it indexes
        configured local doc roots directly.
        """
        from virtuoso_bridge.runtime_paths import cache_dir as runtime_cache_dir
        from virtuoso_bridge.virtuoso.docs_search import (
            cache_remote_doc_matches,
            find_remote_doc_matches,
            remap_results_to_remote,
            resolve_doc_roots,
            search_docs,
            search_remote_docs,
        )

        safe_limit = max(limit, 0)
        cache_root = (
            Path(cache_dir).expanduser() if cache_dir else runtime_cache_dir("docs_search")
        ) / self._skill_finder_cache_host()
        index = {
            "cache_root": cache_root,
            "limit": safe_limit,
            "rebuild": rebuild_index,
            "progress": progress,
        }
        runner = None if doc_roots else self.docs_runner
        if runner is None:
            roots = resolve_doc_roots(doc_roots) if doc_roots else self._local_doc_roots()
            return {
                "doc_roots": [str(root) for root in roots],
                "results": search_docs(query, roots, **index),
            }

        remote_roots = self._discover_remote_doc_roots(runner)
        if not remote_roots:
            return {"doc_roots": [], "results": []}
        try:
            results = search_remote_docs(runner, query, remote_roots, **index)
        except Exception as exc:
            logger.warning("search_docs: remote index failed, falling back to candidate download: %s", exc)
            matches = find_remote_doc_matches(runner, query, remote_roots, limit=safe_limit)
            local_roots, root_map = cache_remote_doc_matches(runner, matches, cache_root)
            results = remap_results_to_remote(
                search_docs(query, local_roots, limit=safe_limit), root_map,
            )
        return {"doc_roots": remote_roots, "results": results}

    def doc_info(
        self,
        doc_roots: list[str | Path] | None = None,
    ) -> dict[str, object]:
        """Report version + structure facts for the configured doc roots.

        In SSH mode this discovers documentation roots on the GUI/
        documentation host and reads version/structure facts there. With
        explicit *doc_roots* (or without a documentation runner) it
        inspects local paths.

        The payload schema is identical for every mode:
        ``{"ok": bool, "doc_roots": [...]}``.
        """
        from virtuoso_bridge.virtuoso.docs_search import (
            doc_root_info_local,
            doc_root_info_remote,
            resolve_doc_roots,
        )

        runner = None if doc_roots else self.docs_runner
        if runner is None:
            roots = resolve_doc_roots(doc_roots) if doc_roots else self._local_doc_roots()
            return {"ok": True, "doc_roots": doc_root_info_local(roots)}
        remote_roots = self._discover_remote_doc_roots(runner)
        if not remote_roots:
            return {"ok": True, "doc_roots": []}
        return {"ok": True, "doc_roots": doc_root_info_remote(runner, remote_roots)}
