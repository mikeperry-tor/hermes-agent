"""Out-of-process Signal send (cron / ``hermes send`` / send_message without a live gateway): raw
signal-cli JSON-RPC with Signal formatting, attachment batching and the process-wide rate-limit
scheduler shared with the gateway adapter. Wired as the plugin's ``standalone_sender_fn``."""

import asyncio
import logging
import time

from plugins.platforms.signal import signal_rate_limit as rl
from plugins.platforms.signal.adapter import _attachment_batches, _encode_batch
from plugins.platforms.signal.signal_format import markdown_to_signal
from gateway.platforms.base import describe_proxy_error, env_proxy_for_redaction  # httpx reads HTTPS_PROXY itself
from gateway.outbound.senders import _error, _success

logger = logging.getLogger(__name__)


async def _signal_send_batch(post, scheduler, rl, idx, n_batches, att_batch, batch_message, target):
    """One Signal batch under the scheduler with rate-limit retries: None on success, False when
    retries were exhausted (batch lost), error dict for a non-rate-limit RPC error."""
    n, max_attempts = len(att_batch), rl.SIGNAL_RATE_LIMIT_MAX_ATTEMPTS
    for attempt in range(1, max_attempts + 1):
        try:
            await scheduler.acquire(n)
            _rpc_t0 = time.monotonic()
            data = await post(att_batch, batch_message)
            if "error" not in data:
                await scheduler.report_rpc_duration(time.monotonic() - _rpc_t0, n)
                return None
            err = data["error"]
            if not rl._is_signal_rate_limit_error(err):
                return _error(f"Signal RPC error on batch {idx + 1}/{n_batches}: {err}")
            server_retry_after = rl._extract_retry_after_seconds(err)
            scheduler.feedback(server_retry_after, n)
            retry_after_label = f"{server_retry_after:.0f}s" if server_retry_after else "unknown"
            if attempt >= max_attempts:
                logger.error("Signal: rate-limit retries exhausted on batch %d/%d (%d attachments lost, "
                             "server retry_after=%s)", idx + 1, n_batches, n, retry_after_label)
                return False
            logger.warning("Signal: rate-limited on batch %d/%d (attempt %d/%d, server retry_after=%s); "
                           "scheduler will pace the retry",
                           idx + 1, n_batches, attempt, max_attempts, retry_after_label)
        except Exception as e:
            if attempt >= max_attempts:
                logger.error("Signal: send error on batch %d/%d after %d attempts: %s",
                             idx + 1, n_batches, attempt, describe_proxy_error(e, env_proxy_for_redaction(target)) or str(e))
                return False
            logger.warning("Signal: transient error on batch %d/%d (attempt %d/%d): %s; will retry",
                           idx + 1, n_batches, attempt, max_attempts, describe_proxy_error(e, env_proxy_for_redaction(target)) or str(e))


async def _send_signal(extra, chat_id, message, media_files=None):
    """signal-cli JSON-RPC send; attachments go in SIGNAL_MAX_ATTACHMENTS_PER_MSG batches metered
    by the process-wide SignalAttachmentScheduler (shared with the gateway adapter's rate-limit state)."""
    try:
        import httpx
    except ImportError:
        return {"error": "httpx not installed"}
    try:
        http_url, account = extra.get("http_url", "http://127.0.0.1:8080").rstrip("/"), extra.get("account", "")
        if not account:
            return {"error": "Signal account not configured"}
        media = media_files or []
        batches = await asyncio.to_thread(_attachment_batches, media, rl.SIGNAL_MAX_ATTACHMENTS_PER_MSG) if media else []
        plain_text, text_styles = markdown_to_signal(message)
        n_batches = len(batches) or 1
        recipient = {"groupId": chat_id[6:]} if chat_id.startswith("group:") else {"recipient": [chat_id]}

        async def _rpc_send(text, *, id_prefix, timeout, attachments=None, styled=False, voice=False):
            params = {"account": account, "message": text, **recipient}
            if styled and text and text_styles:
                params["textStyle" if len(text_styles) == 1 else "textStyles"] = (
                    text_styles[0] if len(text_styles) == 1 else text_styles)
            if attachments:
                params["attachments"] = attachments
                if voice:
                    params["voiceNote"] = True
            payload = {"jsonrpc": "2.0", "method": "send", "params": params,
                       "id": f"{id_prefix}_{int(time.time() * 1000)}"}
            async with httpx.AsyncClient(timeout=timeout) as client:
                return await client.post(f"{http_url}/api/v1/rpc", json=payload)

        async def _post(batch_attachments, batch_message):
            resp = await _rpc_send(batch_message, id_prefix="send", attachments=batch_attachments, styled=True,
                                   voice=voice_note,
                                   timeout=rl._signal_send_timeout(len(batch_attachments)))
            resp.raise_for_status()
            return resp.json()
        scheduler = rl.get_scheduler()
        logger.info("send_message Signal: scheduler state=%s, %d attachment(s) in %d batch(es)",
                    scheduler.state(), len(media), n_batches)
        warnings = []
        attempted = delivered = 0
        for idx, (voice_note, paths) in enumerate(batches or [(False, [])]):
            att_batch, skipped = await asyncio.to_thread(
                _encode_batch, paths, voice_note=voice_note) if paths else ([], [])
            warnings.extend(skipped)
            if not att_batch and (attempted or idx + 1 < n_batches or not plain_text.strip()):
                continue
            n = len(att_batch)
            if n > 0 and (estimated := scheduler.estimate_wait(n)) >= rl.SIGNAL_BATCH_PACING_NOTICE_THRESHOLD:
                # Best-effort one-shot RPC for a user-facing pacing notice.
                try:
                    await _rpc_send(f"(More attachments coming, pausing ~{rl._format_wait(estimated)} "
                                    f"for Signal rate limit, batch {idx + 1}/{n_batches}.)", id_prefix="notice", timeout=30.0)
                except Exception as _e:
                    logger.warning("Signal: inline notice failed: %s", describe_proxy_error(_e, env_proxy_for_redaction(http_url)) or _e)
            outcome = await _signal_send_batch(
                _post, scheduler, rl, idx, n_batches, att_batch, plain_text if not attempted else "", http_url)
            del att_batch
            attempted += 1
            if outcome is False:
                warnings.append(f"Signal batch {idx + 1}/{n_batches} failed after retries")
            elif outcome is not None:
                return dict(outcome, warnings=warnings) if warnings else outcome
            else:
                delivered += 1
        if not delivered:
            return _error("Signal: " + ("; ".join(warnings) or "no text or attachments to send"))
        # Result-safe chat identifier for tool transcripts/log consumers.
        return _success("signal", "group:***" if str(chat_id).startswith("group:") else chat_id, warnings)
    except Exception as e:
        return _error(f"Signal send failed: {describe_proxy_error(e, env_proxy_for_redaction(extra.get('http_url', 'http://127.0.0.1:8080'))) or e}")


async def standalone_send(pconfig, chat_id, message, *, thread_id=None, media_files=None, force_document=False):
    """Send explicit voice notes unless the caller requests documents."""
    if force_document and media_files:
        media_files = [(path, False) for path, _ in media_files]
    return await _send_signal(getattr(pconfig, "extra", None) or {}, chat_id, message, media_files=media_files)
