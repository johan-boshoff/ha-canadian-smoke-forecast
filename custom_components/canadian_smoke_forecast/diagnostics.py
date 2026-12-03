"""Small diagnostics without locations, names, cache keys or raw payloads."""
async def async_get_config_entry_diagnostics(hass, entry):
    coordinator = getattr(entry, 'runtime_data', None)
    if coordinator is None:
        # Setup failed or is retrying (for example, an unreadable cache).
        return {'status': 'not_loaded', 'entry_state': entry.state.value, 'setup_error': entry.reason}
    snapshot = coordinator.data.get(entry.entry_id)
    error = coordinator.collection_errors.get(entry.entry_id)
    if snapshot is None:
        return {'status': 'unavailable', 'error': coordinator.last_error, 'collection_error': error}
    return {**{k: snapshot.to_dict()[k] for k in (
        'status', 'completeness', 'stale', 'model_run', 'latest_advertised_run',
        'valid_count', 'missing_count', 'requests', 'cooldown_until', 'warnings')},
        'collection_error': error}
