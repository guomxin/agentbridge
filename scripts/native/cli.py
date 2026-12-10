"""Native macOS maintenance entry. Planning is the release default."""
from __future__ import annotations
import argparse
import json
import sys
import uuid
from pathlib import Path
from common import external, save, timestamp

# scripts/native is the entrypoint directory; use this checkout's shared CI modules.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', help='Private JSON result outside the repository')
    commands = parser.add_subparsers(dest='command', required=True)
    validation = commands.add_parser('validate')
    modes = validation.add_mutually_exclusive_group()
    modes.add_argument('--full', action='store_true')
    modes.add_argument('--changed', action='store_true', help='Run development checks for changed files')
    validation.add_argument('--base', metavar='REF', help='Ancestor to compare for --changed (default: HEAD)')
    validation.add_argument('--plugin', action='store_true')
    validation.add_argument('--test', action='append', default=[])
    publish = commands.add_parser('publish')
    publish.add_argument('--profile', required=True)
    publish.add_argument('--host', default=None)
    publish.add_argument('--user', default=None)
    publish.add_argument('--remote-root', default=None)
    publish.add_argument('--identity')
    publish.add_argument('--known-hosts')
    publish.add_argument('--github-identity')
    publish.add_argument('--github-known-hosts')
    publish.add_argument('--host-profile')
    publish.add_argument('--nanobot-profile', help='Private Mac pilot profile pinned by the environment profile')
    publish.add_argument('--pi-profile', help='Private Pi host profile pinned by the environment profile')
    publish.add_argument('--authorization')
    publish.add_argument('--gateway-maintenance-receipt',
                         help='Explicitly enable the Gateway stopped for this candidate and config switch')
    publish.add_argument('--identity-label', action='append', default=[])
    publish.add_argument('--expect-endpoint', action='append', default=[])
    publish.add_argument('--offline', action='store_true', help='No network, predecessor remains unverified')
    action = publish.add_mutually_exclusive_group()
    action.add_argument('--check-predecessor', action='store_true',
                        help='Before committing, check the working-tree release policy against the live predecessor')
    action.add_argument('--prepare', action='store_true',
                        help='Check release inputs online and prepare or reuse the local Full and wheel without deploying')
    action.add_argument('--apply', action='store_true', help='Explicit production operation, requires reviewed host authorization')
    publish.add_argument('--resume', action='store_true')
    rollback = publish.add_mutually_exclusive_group()
    rollback.add_argument('--rollback-nanobot', action='store_true', help='Restore the recorded NanoBot host after an approved publication')
    rollback.add_argument('--rollback-pi', action='store_true', help='Restore the recorded Pi host after an approved publication')
    rollback.add_argument('--restore-pi-from', metavar='CHECKOUT',
                          help='Recover the same published Pi host from its verified prior checkout')
    publish.add_argument('--reuse-validation', action='store_true')
    status = commands.add_parser('publish-status', help='Read the independent CI result for a completed main publication')
    status.add_argument('--publish-report', required=True, help='Private receipt from the successful publish --apply')
    status.add_argument('--wait', action='store_true', help='Wait up to 45 minutes for CI without delaying publication')
    host = commands.add_parser('host')
    host.add_argument('action', choices=['render', 'review', 'register', 'status', 'start', 'stop', 'restart'])
    host.add_argument('--profile', required=True)
    host.add_argument('--destination')
    host.add_argument('--ownership-evidence')
    host.add_argument('--kind', choices=['gateway', 'tunnel'], default='gateway')
    host.add_argument('--authorization')
    host.add_argument('--publish-candidate', help='Exact candidate for a managed plugin-path maintenance stop')
    host.add_argument('--replacement-config', help='Reviewed private config copy changing one plugin load path')
    host.add_argument('--maintenance-receipt', help='New private receipt for a publish maintenance stop')
    args = parser.parse_args()
    if sys.version_info < (3, 12):
        parser.error('Python 3.12+ required')
    report = external(args.report) if args.report else Path.home() / '.local/state/agentbridge/maintenance' / ('native-run-' + uuid.uuid4().hex + '.json')
    if args.command == 'publish-status' and report == Path(args.publish_report).expanduser().resolve():
        parser.error('Choose a status report destination separate from the original publication receipt')
    timeline = None
    try:
        if args.command == 'publish-status':
            from release_timing import publication_status
            result = publication_status(args.publish_report, wait=args.wait)
        elif args.command == 'validate':
            from validation import validate
            result = validate(full=args.full, tests=args.test, plugin=args.plugin, changed=args.changed, base=args.base)
        elif args.command == 'publish':
            from publish import apply_profile_defaults
            apply_profile_defaults(args)
            if args.prepare and (args.offline or args.resume or args.rollback_nanobot or args.rollback_pi or args.restore_pi_from):
                raise ValueError('--prepare is for an online read-only preflight of a new release')
            if args.apply and (not args.host_profile or not args.authorization):
                raise ValueError('--apply requires --host-profile and --authorization')
            if args.gateway_maintenance_receipt and (args.resume or args.rollback_nanobot or args.rollback_pi or args.restore_pi_from):
                raise ValueError('Gateway maintenance start cannot be combined with resume or host rollback')
            if args.check_predecessor:
                if (args.offline or args.resume or args.rollback_nanobot or args.rollback_pi or args.restore_pi_from
                        or args.gateway_maintenance_receipt):
                    raise ValueError('--check-predecessor requires an online check of a new release')
                from publish import check_predecessor
                result = check_predecessor(args)
            elif args.restore_pi_from:
                from pi_same_release import restore_published
                result = restore_published(args)
            else:
                from publish import Publisher
                publisher = Publisher(args)
                if (args.prepare or args.apply) and not (args.rollback_pi or args.rollback_nanobot):
                    from release_timing import release_times, timing_directory
                    timeline = timing_directory(publisher)
                    release_times(timeline, start=not args.resume)
                if args.prepare:
                    result = publisher.prepare()
                elif args.apply:
                    result = publisher.execute()
                else:
                    result = publisher.plan(offline=args.offline)
        else:
            import lifecycle
            config = lifecycle.settings(args.profile)
            maintenance = (args.publish_candidate, args.replacement_config, args.maintenance_receipt)
            if any(maintenance):
                if args.action != 'stop' or args.kind != 'gateway' or not all(maintenance) or not args.authorization:
                    raise ValueError('Maintenance requires Gateway stop, authorization, candidate, replacement config and receipt')
                import gateway_maintenance
                result = gateway_maintenance.stop(config, args.authorization, args.publish_candidate,
                                                  args.replacement_config, args.maintenance_receipt)
            elif args.action == 'render':
                if not args.destination:
                    raise ValueError('render requires a new --destination')
                result = lifecycle.render(config, args.destination)
            elif args.action == 'review':
                result = lifecycle.review(config)
            elif args.action == 'register':
                if not args.destination or not args.ownership_evidence:
                    raise ValueError('Registration requires --destination and --ownership-evidence')
                result = lifecycle.register(config, args.ownership_evidence, args.destination)
            else:
                if args.action in ('start', 'restart') and not args.authorization:
                    raise ValueError('Activation requires --authorization')
                result = lifecycle.manage(config, args.action, args.kind, args.authorization)
        code = 2 if result.get('status') in {'full_required', 'needs_alignment', 'blocked', 'pending', 'ci_failed', 'ci_unavailable'} else 0
        result.update(checkedAt=timestamp(), exitCode=code)
    except (ValueError, RuntimeError, OSError, KeyError) as error:
        # No child stdout/stderr or private configuration in this report.
        result = {'status': 'failed', 'errorType': type(error).__name__,
                  'checkedAt': timestamp(), 'exitCode': 2}
        if type(error) in (ValueError, RuntimeError):
            result['reason'] = str(error)
        print('Native maintenance failed: ' + type(error).__name__ + '; inspect inputs and private evidence.', file=sys.stderr)
        code = 2
    if timeline is not None:
        if args.apply:
            from publish_progress import reported_stages
            stages = reported_stages(publisher)
            if stages:
                result['hostStages'] = stages
        result.setdefault('commit', publisher.commit)
        result['timing'] = release_times(timeline, published=result.get('pushed') is True and code == 0)
    if report:
        if args.command in {'publish', 'publish-status'}:
            result['reportPath'] = str(report)
        result['command'] = args.command
        save(report, result)
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
