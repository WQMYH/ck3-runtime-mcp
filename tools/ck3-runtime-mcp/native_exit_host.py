"""Original-owner state-callback close; independent of the business request slot."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import time

import native_exit_state as material


def _material(version):
    if type(version) is int and version in {5,6}:
        import native_exit_application
        return native_exit_application
    if type(version) is int and version == 4:
        import native_exit_outcome
        return native_exit_outcome
    if type(version) is int and version == 3:
        return material
    raise ValueError('unknown original state-exit contract')


def _utc():
    return datetime.now(timezone.utc).isoformat()


def _source(stream,cursor,source):
    import cold_start as cold
    from observation import _generation
    size=cold._exit_source(stream,cursor)
    current=Path(stream.name).stat()
    prefix=bytes.fromhex(source['prefix'])
    if (source['blocked'] is not False or len(prefix)>128
            or source['offset']!=cursor['start'] or _generation(current)!=source['generation']):
        raise cold.Error('original state exit source generation changed')
    stream.seek(0)
    if stream.read(len(prefix))!=prefix:
        raise cold.Error('original state exit source prefix changed')
    return size


def _start(domain):
    import cold_start as cold
    from observation import _generation
    with cold._exit_log(domain.root/'logs/debug.log') as stream:
        info=os.fstat(stream.fileno());current=(domain.root/'logs/debug.log').stat();size=info.st_size
        stream.seek(0);prefix=stream.read(min(128,size)).hex()
        if size:stream.seek(size-1)
        fragment=bool(size and stream.read(1)!=b'\n')
        identity=[info.st_dev,info.st_ino]
        source={'generation':_generation(current),'prefix':prefix,'offset':size,
                'blocked':False,'skip_fragment':fragment}
        cursor={'identity':identity,'offset':size,'start':size,'skip_fragment':fragment}
        _source(stream,cursor,source)
    return cursor,source


def _capture(domain, proof, *, through=None):
    import cold_start as cold
    selected = _material(proof['v'])
    cursor=proof['log']
    with cold._exit_log(domain.root/'logs/debug.log') as stream:
        end=_source(stream,cursor,proof['source'])
        if through is not None:
            if not cursor['offset'] <= through <= end:
                raise cold.Error('original application quit final log cut changed')
            end = through
        stream.seek(cursor['offset']);raw=stream.read(min(65536,end-cursor['offset']))
        _source(stream,cursor,proof['source'])
    offset=cursor['offset'];progress=False
    for line in raw.splitlines(keepends=True):
        if not line.endswith(b'\n'):
            break
        text=line.decode('utf-8','replace').rstrip('\r\n')
        following=offset+len(line)
        if cursor.get('skip_fragment'):
            if 'ck3exit>' in text:
                raise cold.Error('exit producer overlaps the original pre-arm fragment')
            cursor['skip_fragment']=False
            proof['pre_arm_fragment']={'offset':offset,'end':following,'sha256':hashlib.sha256(line).hexdigest()}
        else:
            parsed=selected.parse_record(text,proof['domain'],proof['material'])
            if parsed is not None:
                proof['records'].append({**parsed,'offset':offset,'end':following,'captured_at_utc':_utc()})
                phases=tuple(row['phase'] for row in proof['records'])
                candidates=(selected.CHAINS if proof['v'] in {4,5,6} else
                            (material.PHASES,('armed','ready_nosave','exit_issued','exit_returned')))
                if not any(chain[:len(phases)]==phases for chain in candidates):
                    raise cold.Error('ambiguous or out-of-order original state-exit phases')
                if proof['v'] == 6 and parsed['phase'] == 'native_quit':
                    commit = proof.get('commit', {})
                    if 'published_at_utc' not in commit or offset < commit['source_cut']:
                        raise cold.Error('native quit precedes its original host commit')
                if proof['v']==4:
                    proof['exit_return_observed']=selected.return_observed(proof['records'])
        offset=following;progress=True
    if not progress and len(raw)==65536:
        raise cold.Error('exit producer line exceeds its bounded reader')
    cursor['offset']=offset
    return progress


def _application_carrier(profile, carrier, version):
    import bootstrap
    implementation = _material(version)
    carrier = implementation.validate_carrier(carrier, bootstrap._profile_passive_epoch(profile),
                                               bootstrap._mouse_context(profile))
    if implementation.carrier_version(carrier) != version:
        raise ValueError('application quit version differs from its original carrier')
    return carrier


def _arm_identity(target, expected):
    from bootstrap import _identity, _plain
    with _plain(target).open('rb') as stream:
        before = os.fstat(stream.fileno())
        identity = _identity(stream)
        data = stream.read(len(expected) + 1)
        current = _plain(target).stat()
        after = os.fstat(stream.fileno())
    if (data != expected or identity != [current.st_dev, current.st_ino]
            or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
            or (before.st_size, before.st_mtime_ns) != (current.st_size, current.st_mtime_ns)):
        raise ValueError('original Application.Quit arm bytes or file identity changed')
    return identity


def _close_application(api, handle, desktop, record, path, checkpoint, domain, selected):
    import cold_start as cold
    from transport import _atomic_text

    version = selected['version']
    implementation = _material(version)
    carrier = _application_carrier(domain.record['profile'], selected['carrier'], version)
    token = domain.record['id']
    started = datetime.now(timezone.utc)
    tick = time.monotonic()
    deadline = tick + 30

    def check():
        if time.monotonic() >= deadline:
            raise cold.Error('original application quit deadline expired')

    def guard():
        cold._identity(api, handle, record)
        if api.process_binding(handle) != (record['pid'], record['session']):
            raise cold.Error('application quit differs from the original held PID/session')
        if not api.running(handle):
            raise cold.Error('original application already exited before quit publication')
        api.non_input(desktop)
        check()

    log, source = _start(domain)
    arm = implementation.compile_arm(token, carrier)
    arm_bytes, idle = arm.encode('utf-8'), implementation.IDLE.encode('utf-8')
    commit_text = implementation.compile_commit(token, carrier) if version == 6 else None
    target = domain.root / 'run' / implementation.REQUEST_FILENAME
    proof = {'v': version, 'contract': carrier['name'], 'domain': token, 'material': deepcopy(carrier),
        'request_id': 1, 'identity': {k: record[k] for k in (*cold.ABSENCE_IDENTITY, 'tid')},
        'phase': 'intent', 'started_at_utc': started.isoformat(),
        'deadline_at_utc': (started + timedelta(seconds=30)).isoformat(), 'started_monotonic': tick,
        'deadline_monotonic': deadline, 'log': log, 'source': source, 'records': [],
        'before': implementation.namespace(domain, check),
        'arm': {'path': str(target), 'sha256': hashlib.sha256(arm_bytes).hexdigest()}}
    record['native_exit'] = proof
    publication = proof['arm']
    active_receipt, active_bytes = publication, arm_bytes

    def release_commit():
        nonlocal active_receipt, active_bytes
        claim = proof['records'][0]
        data = commit_text.encode('utf-8')
        commit = {'sha256': hashlib.sha256(data).hexdigest(),
            'claim_end': claim['end'], 'claim_sha256': hashlib.sha256(claim['raw'].encode('utf-8')).hexdigest(),
            'prior_identity': publication['published_identity'], 'claimed_at_utc': _utc(),
            'claimed_monotonic': time.monotonic()}
        proof['commit'] = commit
        cold._save_launch(path, record, checkpoint)
        guard()
        if _arm_identity(target, arm_bytes) != commit['prior_identity']:
            raise cold.Error('original application arm was replaced before commit')
        with cold._exit_log(domain.root / 'logs/debug.log') as stream:
            commit['source_cut'] = _source(stream, log, source)
        while _capture(domain, proof, through=commit['source_cut']):
            check()
        check()
        _atomic_text(target, commit_text)
        commit.update(published_at_utc=_utc(), published_monotonic=time.monotonic(),
                      published_identity=_arm_identity(target, data))
        active_receipt, active_bytes = commit, data
        cold._save_launch(path, record, checkpoint)

    def retract():
        # A consumed arm may already be in the GUI queue. Never replay it.
        if 'published_identity' in active_receipt and 'os_exit_monotonic' not in proof:
            try:
                if _arm_identity(target, active_bytes) != active_receipt['published_identity']:
                    raise ValueError('published application arm was replaced')
                _atomic_text(target, implementation.IDLE)
                _arm_identity(target, idle)
                active_receipt['retracted_at_utc'] = _utc()
            except Exception as error:
                active_receipt['retraction_error'] = repr(error)

    try:
        guard()
        publication.update(idle_identity=_arm_identity(target, idle), claimed_at_utc=_utc())
        proof['phase'] = 'waiting'
        cold._save_launch(path, record, checkpoint)
        guard()
        if _arm_identity(target, idle) != publication['idle_identity']:
            raise cold.Error('original idle application arm was replaced after claim')
        with cold._exit_log(domain.root / 'logs/debug.log') as stream:
            _source(stream, log, source)
        check()
        _atomic_text(target, arm)
        publication.update(published_at_utc=_utc(), published_identity=_arm_identity(target, arm_bytes))
        cold._save_launch(path, record, checkpoint)
        while True:
            alive = api.running(handle)
            observed = time.monotonic()
            if not alive:
                proof.update(os_exit_monotonic=observed, os_exit_observed_at_utc=_utc())
                with cold._exit_log(domain.root / 'logs/debug.log') as stream:
                    proof['final_log_end'] = _source(stream, proof['log'], proof['source'])
                while _capture(domain, proof, through=proof['final_log_end']):
                    pass
                proof.update(exit_code=api.exit_code(handle), after=implementation.namespace(domain),
                    phase='observed_terminal', finished_at_utc=_utc())
                break
            if observed >= deadline:
                retract()
                proof.update(phase='incomplete', finished_at_utc=_utc())
                break
            if _capture(domain, proof):
                cold._save_launch(path, record, checkpoint)
            if (commit_text is not None and 'commit' not in proof
                    and [row['phase'] for row in proof['records']] == ['quit_claimed']):
                release_commit()
            remaining = max(0, int((deadline - time.monotonic()) * 1000))
            api.running(handle, min(100, remaining))
    except BaseException as error:
        retract()
        proof.update(phase='unknown', failure={'error': repr(error), 'observed_at_utc': _utc()})
        cold._save_launch(path, record, checkpoint)
        raise
    cold._save_launch(path, record, checkpoint)


def close(api,handle,desktop,hwnd,record,path,checkpoint,domain):
    import bootstrap
    import cold_start as cold
    from transport import _atomic_text
    if 'native_exit' in record:
        return  # A lost result cannot authorize publication or WM_CLOSE again.
    domain.verify()
    selected=domain.record.get('native_exit',{})
    if (type(selected.get('version')) is not int or selected['version'] not in {3,4,5,6}
            or selected.get('domain')!=domain.record['id']
            or record.get('userdata')!={'root':str(domain.root),'id':domain.record['id'],
                                      'identity':domain.record['directories']['']}):
        raise cold.Error('state exit needs its original owned generation')
    if selected['version'] in {5,6}:
        return _close_application(api,handle,desktop,record,path,checkpoint,domain,selected)
    carrier=bootstrap._state_carrier(domain.record['profile'],selected['carrier'])
    implementation=_material(selected['version'])
    thread=api.window_tid(hwnd)
    if type(thread) is not int or not 0<thread<2**32:
        raise cold.Error('state exit needs the actual bound window thread')
    started=datetime.now(timezone.utc);deadline=time.monotonic()+30
    log,source=_start(domain)
    arm=implementation.compile_arm(domain.record['id'],carrier)
    target=domain.root/'run'/implementation.REQUEST_FILENAME
    proof={'v':selected['version'],'domain':domain.record['id'],'material':deepcopy(carrier),'request_id':1,
           'identity':{k:record[k] for k in (*cold.ABSENCE_IDENTITY,'tid')},'hwnd':hwnd,
           'window_thread_id':thread,'phase':'intent','started_at_utc':started.isoformat(),
           'deadline_at_utc':(started+timedelta(seconds=30)).isoformat(),'log':log,'source':source,
           'sent':[],'records':[],'before':cold._exit_files(domain),
           'arm':{'path':str(target),'sha256':hashlib.sha256(arm.encode('utf-8')).hexdigest()}}
    if proof['v']==4:
        proof.update(contract=implementation.CONTRACT,exit_return_observed=False)
    record['native_exit']=proof
    try:
        cold._exit_input_guard(api,handle,desktop,hwnd,record)
        bootstrap._plain(target)
        if target.read_bytes()!=implementation.IDLE.encode('utf-8'):
            raise cold.Error('original resource arm is no longer idle; never overwrite it')
        proof['arm']['claimed_at_utc']=_utc()
        cold._save_launch(path,record,checkpoint)
        cold._exit_input_guard(api,handle,desktop,hwnd,record)
        if time.monotonic()>=deadline:
            raise cold.Error('original state close deadline exhausted before arm publication')
        _atomic_text(target,arm)
        if target.read_bytes()!=arm.encode('utf-8'):
            raise cold.Error('original state close arm publication is uncertain')
        proof['arm']['published_at_utc']=_utc()
        cold._save_launch(path,record,checkpoint)
        cold._exit_send(api,handle,desktop,hwnd,record,path,checkpoint,'close',deadline=deadline)
        while True:
            _capture(domain,proof)
            cold._save_launch(path,record,checkpoint)
            if not api.running(handle):
                if proof['v']==4:
                    proof.update(os_exit_observed_at_utc=_utc(),
                                 os_exit_within_deadline=time.monotonic()<=deadline)
                _capture(domain,proof)
                proof.update(exit_code=api.exit_code(handle),after=cold._exit_files(domain),
                             phase='observed_terminal',finished_at_utc=_utc())
                break
            if time.monotonic()>=deadline:
                proof.update(phase='incomplete',finished_at_utc=_utc())
                break
            api.running(handle,100)
    except BaseException as error:
        proof.update(phase='unknown',failure={'error':repr(error),'observed_at_utc':_utc()})
        cold._save_launch(path,record,checkpoint)
        raise
    cold._save_launch(path,record,checkpoint)


def _normal_application(record):
    import cold_start as cold
    proof = record['native_exit']
    version = proof['v']
    implementation = _material(version)
    carrier = _application_carrier(record['native_world']['binding']['profile'], proof['material'], version)
    arm, cursor, source = proof['arm'], proof['log'], proof['source']
    lower, deadline, os_exit, finished = (datetime.fromisoformat(proof[key]) for key in
        ('started_at_utc', 'deadline_at_utc', 'os_exit_observed_at_utc', 'finished_at_utc'))
    claimed, published = (datetime.fromisoformat(arm[key]) for key in ('claimed_at_utc', 'published_at_utc'))
    terminal = datetime.fromisoformat(record['terminal']['observed_at_utc'])
    original_arm = implementation.compile_arm(proof['domain'], carrier, proof['request_id'])
    start_tick, end_tick, exit_tick = (proof[key] for key in
        ('started_monotonic', 'deadline_monotonic', 'os_exit_monotonic'))
    if (not all(type(n) in (int, float) and -float('inf') < n < float('inf') for n in (start_tick, end_tick, exit_tick))
            or end_tick != start_tick + 30 or not start_tick <= exit_tick <= end_tick
            or not all(x.utcoffset() is not None for x in (lower, deadline, claimed, published, os_exit, finished, terminal))
            or deadline - lower != timedelta(seconds=30) or not lower <= claimed <= published <= os_exit <= deadline
            or not os_exit <= finished <= terminal):
        return False
    if (proof['contract'] != carrier['name'] or proof['phase'] != 'complete' or 'failure' in proof
            or record['phase'] != 'EXITED' or record['terminal']['kind'] != 'verified_process_handle_signaled'
            or any(k in record for k in ('force_exit', 'cleanup_pending', 'cleanup_errors', 'error'))
            or type(proof['exit_code']) is not int or proof['exit_code'] != 0
            or proof['domain'] != record['userdata']['id']
            or proof['identity'] != {k: record[k] for k in (*cold.ABSENCE_IDENTITY, 'tid')}
            or arm['path'] != str(Path(record['userdata']['root']) / 'run' / implementation.REQUEST_FILENAME)
            or arm['sha256'] != hashlib.sha256(original_arm.encode('utf-8')).hexdigest()
            or any(key in arm for key in ('retracted_at_utc', 'retraction_error'))
            or proof['before'] != proof['after']
            or not all(implementation.valid_namespace(proof[key]) for key in ('before', 'after'))):
        return False
    for identity in (arm['idle_identity'], arm['published_identity'], cursor['identity']):
        if type(identity) is not list or len(identity) != 2 or any(type(n) is not int or n <= 0 for n in identity):
            return False
    offset = cursor['start']
    if (type(offset) is not int or offset < 0 or source['offset'] != offset
            or source['blocked'] is not False or type(source['skip_fragment']) is not bool
            or len(bytes.fromhex(source['prefix'])) > 128
            or type(source['generation']) is not str
            or not source['generation'].startswith(f"{cursor['identity'][0]}:{cursor['identity'][1]}:")
            or type(proof['final_log_end']) is not int
            or type(cursor['offset']) is not int or not offset <= cursor['offset'] <= proof['final_log_end']
            or tuple(row['phase'] for row in proof['records']) != implementation.PHASES):
        return False
    for row in proof['records']:
        parsed = implementation.parse_record(row['raw'], proof['domain'], carrier, proof['request_id'])
        observed = datetime.fromisoformat(row['captured_at_utc'])
        if (parsed is None or any(row.get(key) != value for key, value in parsed.items())
                or observed.utcoffset() is None or not published <= observed <= finished
                or type(row['offset']) is not int or type(row['end']) is not int
                or not offset <= row['offset'] < row['end'] <= cursor['offset']):
            return False
        offset = row['end']
    if version == 6:
        commit = proof['commit']
        claim, native = proof['records']
        release_claimed, release_published = (datetime.fromisoformat(commit[key]) for key in
            ('claimed_at_utc', 'published_at_utc'))
        claim_seen = datetime.fromisoformat(claim['captured_at_utc'])
        native_seen = datetime.fromisoformat(native['captured_at_utc'])
        claim_tick, release_tick = commit['claimed_monotonic'], commit['published_monotonic']
        commit_bytes = implementation.compile_commit(proof['domain'], carrier, proof['request_id']).encode('utf-8')
        identity = commit['published_identity']
        if (commit['sha256'] != hashlib.sha256(commit_bytes).hexdigest()
                or commit['claim_end'] != claim['end']
                or commit['claim_sha256'] != hashlib.sha256(claim['raw'].encode('utf-8')).hexdigest()
                or commit['prior_identity'] != arm['published_identity'] or identity == commit['prior_identity']
                or type(identity) is not list or len(identity) != 2 or any(type(n) is not int or n <= 0 for n in identity)
                or any(key in commit for key in ('retracted_at_utc', 'retraction_error'))
                or type(commit['source_cut']) is not int or not claim['end'] <= commit['source_cut'] <= native['offset']
                or not all(type(n) in (int, float) for n in (claim_tick, release_tick))
                or not start_tick <= claim_tick <= release_tick <= exit_tick
                or release_claimed.utcoffset() is None or release_published.utcoffset() is None
                or not claim_seen <= release_claimed <= release_published <= min(os_exit, native_seen)):
            return False
    return True


def normal(record):
    """Validate the original callbacks, no-save namespace and verified OS exit."""
    import bootstrap
    import cold_start as cold
    try:
        proof=record['native_exit'];carrier=proof['material']
        if isinstance(proof,dict) and type(proof.get('v')) is int and proof['v'] in {5,6}:
            return _normal_application(record)
        implementation=_material(proof['v'])
        bootstrap._state_carrier(record['native_world']['binding']['profile'],carrier)
        cold._exit_window_thread(record)
        lower=datetime.fromisoformat(proof['started_at_utc'])
        deadline=datetime.fromisoformat(proof['deadline_at_utc'])
        finished=datetime.fromisoformat(proof['finished_at_utc'])
        terminal=datetime.fromisoformat(record['terminal']['observed_at_utc'])
        arm=proof['arm'];claimed=datetime.fromisoformat(arm['claimed_at_utc'])
        published=datetime.fromisoformat(arm['published_at_utc'])
        original_arm=implementation.compile_arm(proof['domain'],carrier)
        if proof['v']==4:
            os_exit=datetime.fromisoformat(proof['os_exit_observed_at_utc'])
            chain=implementation.issued_chain(proof['records'])
            for row in proof['records']:
                parsed=implementation.parse_record(row['raw'],proof['domain'],carrier,proof['request_id'])
                chain=chain and parsed is not None and all(row.get(key)==value for key,value in parsed.items())
            outcome=(proof['contract']==implementation.CONTRACT
                     and type(proof['exit_return_observed']) is bool
                     and proof['exit_return_observed']==implementation.return_observed(proof['records'])
                     and proof['os_exit_within_deadline'] is True and os_exit.tzinfo is not None
                     and published<=os_exit<=deadline and os_exit<=finished)
        else:
            chain=material.complete(proof['records'])
            outcome=finished<=deadline
        valid=(proof['phase']=='complete' and outcome
            and 'failure' not in proof and proof['sent']==['close'] and proof['request_enqueued'] is True
            and proof['request_id']==1 and type(proof['request_id']) is int
            and proof['domain']==record['userdata']['id']
            and proof['identity']=={k:record[k] for k in (*cold.ABSENCE_IDENTITY,'tid')}
            and arm['path']==str(Path(record['userdata']['root'])/'run'/implementation.REQUEST_FILENAME)
            and arm['sha256']==hashlib.sha256(original_arm.encode('utf-8')).hexdigest()
            and all(value.tzinfo is not None for value in (lower,deadline,finished,terminal,claimed,published))
            and deadline-lower==timedelta(seconds=30) and lower<=claimed<=published<=finished
            and finished<=terminal and chain
            and type(proof['exit_code']) is int and proof['exit_code']==0
            and isinstance(proof['before'],dict) and proof['before']==proof['after'] and record['phase']=='EXITED'
            and record['terminal']['kind']=='verified_process_handle_signaled'
            and not any(k in record for k in ('force_exit','cleanup_pending','cleanup_errors','error')))
        cursor=proof['log'];offset=cursor['start']
        source=proof['source']
        valid=(valid and isinstance(cursor['identity'],list) and len(cursor['identity'])==2
               and all(type(n) is int and n>0 for n in cursor['identity'])
               and type(offset) is int and offset>=0 and type(cursor['offset']) is int
               and cursor['offset']>=offset and source['offset']==offset
               and isinstance(source['generation'],str) and bool(source['generation'])
               and source['blocked'] is False and type(source['skip_fragment']) is bool)
        for row in proof['records']:
            observed=datetime.fromisoformat(row['captured_at_utc'])
            valid=(valid and type(row['offset']) is int and type(row['end']) is int
                   and offset<=row['offset']<row['end']<=cursor['offset'] and published<=observed<=finished)
            offset=row['end']
        return bool(valid)
    except (KeyError,TypeError,ValueError,OverflowError,cold.Error):
        return False
