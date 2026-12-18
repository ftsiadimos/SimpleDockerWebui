"""Docker helper utilities: stats collection, human-readable sizes."""
import logging
import time
from collections import deque
from datetime import datetime, timezone

import docker

from app.models import DockerServer, GitRepoConfig, ContainerActivity
from app import git_service

log = logging.getLogger(__name__)


DOCKER_EVENT_ACTIONS = {
    'create': 'created',
    'destroy': 'deleted',
    'die': 'stopped',
    'kill': 'killed',
    'pause': 'paused',
    'restart': 'restarted',
    'start': 'started',
    'stop': 'stopped',
    'unpause': 'unpaused',
}


def _get_recent_docker_events(client, limit=20):
    """Return recent container lifecycle events from the Docker daemon."""
    now = int(time.time())
    try:
        events = client.events(
            since=now - (7 * 24 * 60 * 60),
            until=now,
            filters={
                'type': ['container'],
                'event': list(DOCKER_EVENT_ACTIONS),
            },
            decode=True,
        )
        recent = deque(maxlen=limit)
        for event in events:
            action = DOCKER_EVENT_ACTIONS.get(
                str(event.get('Action', event.get('status', ''))).lower()
            )
            if not action:
                continue
            attributes = event.get('Actor', {}).get('Attributes') or {}
            event_time = event.get('time')
            recent.append({
                'id': event.get('Actor', {}).get('ID')
                      or event.get('id', ''),
                'name': attributes.get('name') or '',
                'action': action,
                'image': attributes.get('image') or '',
                'timestamp': datetime.fromtimestamp(event_time, timezone.utc)
                if event_time is not None else datetime.now(timezone.utc),
            })
        return sorted(recent, key=_activity_sort_key, reverse=True)
    except Exception:
        log.exception("Failed to read recent Docker container events")
        return []


def _activity_sort_key(activity):
    timestamp = activity.get('timestamp')
    if timestamp is None:
        return 0.0
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp.timestamp()


def _same_container(first, second):
    first_id = str(first.get('id') or '')
    second_id = str(second.get('id') or '')
    return bool(first_id and second_id) and (
        first_id.startswith(second_id) or second_id.startswith(first_id)
    )


def _coalesce_docker_restarts(events):
    """Hide the low-level events that make up a container restart."""
    restarts = [event for event in events if event['action'] == 'restarted']
    component_actions = {'killed', 'stopped', 'started'}
    coalesced = []
    for event in events:
        if event['action'] not in component_actions:
            coalesced.append(event)
            continue
        is_restart_component = any(
            _same_container(event, restart)
            and abs(_activity_sort_key(event) - _activity_sort_key(restart)) <= 30
            for restart in restarts
        )
        if not is_restart_component:
            coalesced.append(event)
    return coalesced


def _merge_recent_activity(recorded, docker_events, limit=10):
    """Merge persisted and Docker events while removing duplicate actions."""
    merged = list(recorded)
    merged_docker_events = []
    for item in _coalesce_docker_restarts(docker_events):
        is_recorded_restart_component = any(
            known['action'] == 'restarted'
            and _same_container(item, known)
            and abs(_activity_sort_key(item) - _activity_sort_key(known)) <= 30
            for known in recorded
        )
        if is_recorded_restart_component:
            continue
        for known in merged_docker_events + recorded:
            ids_match = _same_container(item, known)
            same_action = item['action'] == known['action']
            same_time = abs(
                _activity_sort_key(item) - _activity_sort_key(known)
            ) <= 10
            if ids_match and same_action and same_time:
                break
        else:
            merged_docker_events.append(item)
    merged.extend(merged_docker_events)
    merged.sort(key=_activity_sort_key, reverse=True)
    return merged[:limit]


def _human_size(bytes_num: int) -> str:
    """Return human-readable size string from bytes (KB/MB/GB).

    Keep output short (e.g. "12.3 MB", "1.23 GB") used for image sizes.
    """
    try:
        b = float(bytes_num)
    except Exception:
        return "0 B"
    units = [(1024**3, 'GB'), (1024**2, 'MB'), (1024, 'KB')]
    for thresh, unit in units:
        if b >= thresh:
            return f"{b / thresh:.2f} {unit}"
    return f"{b:.0f} B"


def get_dashboard_stats():
    """Collect global dashboard stats and recent activity."""
    stats = {
        'servers_count': len(DockerServer.query.all()),
        'containers_count': 0,
        'running_count': 0,
        'images_count': 0,
        'total_images': 0,
        'total_images_size_gb': '0.00 GB',
        'networks_count': 0,
        'volumes_count': 0,
        'compose_stacks_count': 0,
        'git_compose_total': 0,
        'recent_activity': [],
    }

    try:
        git_config = GitRepoConfig.get_config()
        if git_config and git_service.is_repo_cloned(git_config.local_path):
            stats['git_compose_total'] = len(git_service.list_compose_files(git_config.local_path))
    except Exception:
        stats['git_compose_total'] = 0

    recorded_activity = []
    try:
        for activity in ContainerActivity.get_recent(limit=30):
            recorded_activity.append({
                'id': activity.container_id,
                'name': activity.container_name,
                'action': activity.action,
                'image': activity.image or '',
                'timestamp': activity.timestamp,
            })
    except Exception:
        log.exception("Failed to read recorded container activity")

    try:
        from app.ssh_tunnel import conf
        client, _ = conf()
        raw_containers = client.containers.list(all=True)
        stats['containers_count'] = len(raw_containers)
        stats['running_count'] = sum(1 for c in raw_containers if getattr(c, 'status', '') == 'running')
        stats['images_count'] = len({
            (c.attrs.get('Config', {}).get('Image', '') if getattr(c, 'attrs', None) else '')
            for c in raw_containers
        })

        images = client.images.list()
        stats['total_images'] = len(images)
        total_images_size_bytes = 0
        for img in images:
            try:
                total_images_size_bytes += img.attrs.get('Size', 0) if getattr(img, 'attrs', None) else 0
            except Exception:
                continue
        stats['total_images_size_gb'] = f"{(total_images_size_bytes / (1024 ** 3)):.2f} GB"

        stats['networks_count'] = len(client.networks.list())
        stats['volumes_count'] = len(client.volumes.list())

        compose_projects = set()
        for c in raw_containers:
            labels = getattr(c, 'labels', {}) or {}
            proj = labels.get('com.docker.compose.project')
            if proj:
                compose_projects.add(proj)
        stats['compose_stacks_count'] = len(compose_projects)

        docker_events = _get_recent_docker_events(client)
        stats['recent_activity'] = _merge_recent_activity(
            recorded_activity, docker_events
        )

    except Exception:
        stats['recent_activity'] = recorded_activity[:10]
        # keep default zero values if Docker is unavailable
        pass

    return stats
