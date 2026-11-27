"""Normalize identity-bound Pippit subscription data independently of account credits."""

import math
from datetime import datetime


def _timestamp(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    except ValueError:
        try:
            date = datetime.fromisoformat(value.replace('Z', '+00:00'))
            if date.tzinfo is None:
                return None
            seconds = date.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    if seconds >= 1e12:
        seconds /= 1000
    return int(seconds) if math.isfinite(seconds) and 0 < seconds <= 253402300799 else None


def _observation(active, level, start, end, checked_at):
    if not isinstance(active, bool):
        return None
    return {'active': active, 'level': level.strip()[:80] if isinstance(level, str) else '',
            'starts_at': _timestamp(start), 'expires_at': _timestamp(end), 'checked_at': checked_at}


def subscription_observation(data, expected_uid, checked_at):
    if not isinstance(data, dict) or not expected_uid or str(data.get('uid') or '') != str(expected_uid):
        return None
    active = data.get('flag')
    level = data.get('cur_vip_level') if active else data.get('expired_vip_level')
    periods = data.get('vip_levels')
    end = _timestamp(data.get('cur_level_end_time')) if active else None
    period = next((p for p in periods if isinstance(p, dict) and p.get('level') == level
                   and (end is None or _timestamp(p.get('end_time')) == end)), {}) if isinstance(periods, list) else {}
    return _observation(active, level, period.get('begin_time') or data.get('start_time'),
                        end or period.get('end_time') or data.get('end_time'), checked_at)
