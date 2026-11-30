"""Bounded explicit owned read workflow and its normal prepared-runtime contract."""
import ast,asyncio,ctypes as C,hashlib,importlib.util,inspect,json,marshal,os,re,sys,threading,time,traceback,types,uuid
from contextlib import ExitStack,contextmanager
from contextvars import ContextVar
from copy import deepcopy
from ctypes import wintypes as W
from datetime import datetime,timedelta,timezone
from pathlib import Path
from types import SimpleNamespace
import bootstrap,cold_start,observation,owned_observation as contract
ROOT=Path(__file__).resolve().parents[2]
IDS=('run_id','branch_id','observation_id','epoch')
LAUNCH=('desktop','pid','tid','created_filetime','session','exe')
POLICY='configured-local-output-containment-v2'
RUNTIME_VERSION=1
CANONICAL_RUNTIME_VERSION=2
CANONICAL_POLICY='canonical-held-private-desktop-v2'
PFA1_WORKFLOW='pfa1.local-review.initialize'
PFA1_MODEL_WORKFLOW='pfa1.local-review.qualify-report'
PFA1_NATIVE_WORKFLOW='pfa1.local-review.report-candid'
WORKFLOWS=('read_only',PFA1_WORKFLOW,PFA1_MODEL_WORKFLOW,PFA1_NATIVE_WORKFLOW)
ROLE_T6=ROOT/'_local/runtime-mcp/background-control/T6'
_rpc_stop=ContextVar('owned_session_rpc_stop',default=None)
_operation_lifetime=ContextVar('owned_session_operation_lifetime',default=None)
_operation_lock=threading.Lock()
_active_profile=None


class InvocationLifetime:
    """The caller's one non-renewable execution lifetime; recovery keeps its own bounds."""
    def __init__(self,profile,deadline_monotonic):
        import cli
        self.started=time.monotonic()
        if (type(deadline_monotonic) not in (int,float)
                or not self.started < deadline_monotonic < float('inf')):
            raise cli.Refused('fresh owned execution requires its original future finite deadline_monotonic')
        self.profile,self.deadline=profile,deadline_monotonic
        self.stop=_rpc_stop.get() or threading.Event()

    def check(self):
        import cli
        if self.stop.is_set():raise cli.Refused('original owned invocation cancelled; stop new work and settle once')
        if time.monotonic()>=self.deadline:
            raise cli.Refused('original owned invocation deadline exhausted; stop new work and settle once')

    def receipt(self):
        return {'profile':self.profile,
            'started_monotonic':self.started,'deadline_monotonic':self.deadline,
            'stop_requested':self.stop.is_set(),'renewable':False}


async def _await_original(worker,on_cancel=None):
    """Keep the owning transport/task alive until the same worker settles."""
    import anyio
    try:return await asyncio.shield(worker)
    except asyncio.CancelledError as cancelled:
        if on_cancel is not None:on_cancel()
        with anyio.CancelScope(shield=True):
            while not worker.done():
                try:await asyncio.shield(worker)
                except asyncio.CancelledError:continue
                except BaseException:break
        try:worker.result()
        except BaseException as error:cancelled.add_note('original worker returned: '+repr(error))
        raise


async def call_owned_session(session,arguments):
    """The owning SDK caller keeps stdio open; a local cancellation is not protocol cancellation."""
    if session._session_read_timeout_seconds is not None:
        raise ValueError('owning SDK session must not abandon the finite original operation on a local read timeout')
    deadline=arguments.get('deadline_monotonic')
    if type(deadline) not in (int,float) or not time.monotonic() < deadline < float('inf'):
        raise ValueError('owning SDK call requires its original finite deadline before submission')
    worker=asyncio.create_task(session.call_tool('owned_session_run',deepcopy(arguments)))
    return await _await_original(worker)


async def terminal_owned_result(call):
    """Join only the original active operation through historical reads; no new effects."""
    value=await call('owned_session_result')
    while ((value.get('operation') or {}).get('phase')=='ADMITTED'
            and value.get('in_process_execution') is True):
        await asyncio.sleep(.2)
        value=await call('owned_session_result')
    return value


def session_resources_released(value):
    """Historical API postconditions, never an empty retained slot or cancel acknowledgment."""
    operation=value.get('operation') or {}
    if operation.get('phase')!='FINISHED':return False
    resources=(operation.get('result') or {}).get('resources') or {}
    release=operation.get('resource_release') or {}
    if (operation.get('spec') or {}).get('runtime_version')==CANONICAL_RUNTIME_VERSION:
        return resources.get('resources_released') is True and resources.get('cleanup_errors')==[]
    return ((resources.get('retained_handles')==0 and resources.get('cleanup_errors')==[]
             and resources.get('custody')!='ORIGINAL_OBJECTS_RETAINED')
            or set(release)=={'at_utc','cleanup_errors'} and isinstance(release['at_utc'],str)
            and release['cleanup_errors']==[])

async def settle_original_resources(call,deadline):
    """Advance only the original pending closeout, within the caller's unchanged finite lifetime."""
    value=await terminal_owned_result(call)
    original=deepcopy(value.get('operation') or {})
    original.pop('resource_release',None)
    while True:
        current=deepcopy(value.get('operation') or {});current.pop('resource_release',None)
        if current!=original:return {**value,'closeout_boundary':'ORIGINAL_OPERATION_CHANGED'}
        if session_resources_released(value):return value
        if (value.get('operation') or {}).get('phase')!='FINISHED':return value
        if type(deadline) not in (int,float) or not time.monotonic()<deadline<float('inf'):
            return {**value,'closeout_boundary':'ORIGINAL_DEADLINE_UNAVAILABLE_OR_EXPIRED'}
        settled=await call('owned_session_settle')
        value=await call('owned_session_result')
        current=deepcopy(value.get('operation') or {});current.pop('resource_release',None)
        if current!=original:return {**value,'closeout_boundary':'ORIGINAL_OPERATION_CHANGED'}
        if session_resources_released(value):return value
        busy=settled.get('pending_operation')==original
        if (settled.get('resources_pending') is not True
                or settled.get('status') not in ('CUSTODY_RETAINED','ORIGINAL_OPERATION_ACTIVE')
                or settled.get('status')=='ORIGINAL_OPERATION_ACTIVE' and not busy
                or 'pending_operation' in settled and not busy):
            return {**value,'closeout_boundary':settled}
        await asyncio.sleep(min(.2,max(0,deadline-time.monotonic())))
        value=await call('owned_session_result')

def utc():return datetime.now(timezone.utc).isoformat()

def put(path,value):contract.surface_write_once(path,value)

def read(path):return json.loads(Path(path).read_text(encoding='utf-8'))

def identity(api,handle):
    image,created=api.identity(handle);pid,session=api.process_binding(handle)
    return {'pid':pid,'created_filetime':created,'session':session,'exe':image}

def configure_windows(api):
    u=api.u32
    for name,args,result in [
        ('CreateWindowExW',(W.DWORD,W.LPCWSTR,W.LPCWSTR,W.DWORD,C.c_int,C.c_int,C.c_int,C.c_int,
                          W.HWND,W.HMENU,W.HINSTANCE,W.LPVOID),W.HWND),
        ('DestroyWindow',(W.HWND,),W.BOOL),('IsWindowVisible',(W.HWND,),W.BOOL),
        ('ShowWindow',(W.HWND,C.c_int),W.BOOL),('IsWindow',(W.HWND,),W.BOOL)]:
        fn=getattr(u,name);fn.argtypes,fn.restype=args,result
    for name,args,result in [('PeekMessageW',(C.POINTER(W.MSG),W.HWND,W.UINT,W.UINT,W.UINT),W.BOOL),
                             ('TranslateMessage',(C.POINTER(W.MSG),),W.BOOL),
                             ('DispatchMessageW',(C.POINTER(W.MSG),),C.c_ssize_t)]:
        fn=getattr(u,name);fn.argtypes,fn.restype=args,result

def emit_marker(api,run,request,manifest):
    """Called by the actual creating thread; durable claim before exactly one destroy."""
    role=request['role']
    if (request['helper']!=manifest or request['selection']!=manifest['selection']
            or role not in {'start','frontier','end'} or api.k32.GetCurrentThreadId()!=manifest['tid']
            or time.monotonic()>=request['deadline_monotonic']):
        raise RuntimeError('marker emission binding/thread/deadline invalid')
    hwnd=manifest['windows'][role]
    if api.u32.IsWindowVisible(hwnd):
        raise RuntimeError('marker was shown; never a hidden boundary')
    put(Path(run)/('surface-'+role+'-claim.json'),request)
    returned=bool(api.u32.DestroyWindow(hwnd))
    receipt={'request':request,'hwnd':hwnd,'tid':manifest['tid'],'identity':manifest['identity'],
             'destroy_returned':returned,'returned_utc':utc(),'returned_monotonic':time.monotonic()}
    put(Path(run)/('surface-'+role+'-receipt.json'),receipt)
    if not returned:raise RuntimeError('DestroyWindow failed; claim spent, no retry')
    return receipt

def boundary_helper(run):
    plan=read(run/'plan.json');api=cold_start.Native();marker.configure_windows(api);windows={};errors=[]
    try:
        desktop=api.object_name(api.u32.GetThreadDesktop(api.k32.GetCurrentThreadId()))
        if desktop!=plan['desktop']:raise RuntimeError('new helper desktop mismatch')
        owner=identity(api,api.open_process(api.k32.GetCurrentProcessId()))
        for role in ('start','frontier','end'):
            windows[role]=int(api.checked(api.u32.CreateWindowExW(0x08000080,'STATIC','',0x80000000,
                              0,0,1,1,None,None,None,None),'never-shown marker '+role))
        manifest={'v':5,'selection':read(run/'owned-observation.json'),'identity':owner,
                  'tid':api.k32.GetCurrentThreadId(),'desktop':desktop,'nonce':uuid.uuid4().hex,'windows':dict(windows)}
        put(run/'surface-helper.json',manifest)
        consumed=set()
        while plan['deadline'] is None or time.monotonic()<plan['deadline']:
            if (run/'helper-stop.json').exists():break
            for role in ('start','frontier','end'):
                request=run/('surface-'+role+'-request.json')
                if role not in consumed and request.exists():
                    consumed.add(role)
                    marker.emit_marker(api,run,read(request),manifest)
                    windows.pop(role,None)
            message=W.MSG()
            while api.u32.PeekMessageW(C.byref(message),None,0,0,1):
                api.u32.TranslateMessage(C.byref(message));api.u32.DispatchMessageW(C.byref(message))
            time.sleep(.01)
        return {'manifest':manifest,'emitted':sorted(consumed)}
    finally:
        for role,hwnd in windows.items():
            if (run/('surface-'+role+'-claim.json')).exists():
                errors.append('spent ambiguous marker retained: '+role);continue
            try:api.checked(api.u32.DestroyWindow(hwnd),'unrequested marker cleanup '+role)
            except Exception as error:errors.append(repr(error))
        errors+=api.dispose();put(run/'helper-cleanup.json',{'errors':errors,'at_utc':utc()})

def _startup_player_row(state, row, generation):
    """Readiness comes from the owned Runtime's actual after-lobby engine hook."""
    if state.setdefault('source_generation', generation) != generation:
        raise RuntimeError('startup player witness changed source generation; no reset')
    marker = re.search(r'file: common/on_action/ck3rt_startup_witness\.txt line: \d+ '
        r'\(ck3rt_startup_witness_after_lobby\): ck3diag> v=1 stage=after_lobby phase=(begin|player|end)$', row['raw'])
    if marker is None:
        return
    phase = marker.group(1)
    if phase == 'begin':
        state.update(phase='BEGUN', player_seen=False)
    elif phase == 'player' and state.get('phase') in {'BEGUN', 'PLAYER'}:
        state.update(phase='PLAYER', player_seen=True)
    elif phase == 'end' and state.get('phase') in {'BEGUN', 'PLAYER'}:
        state['phase'] = 'READY' if state.get('player_seen') is True else 'NO_PLAYER'


def drain_startup(source, cursor, binding, progress, *, until=None, startup_marker=False, startup_state=None):
    """One finite same-source prefix through the existing T2 reader; no public cursor write."""
    with cold_start._exit_log(source) as stream:
        info = os.fstat(stream.fileno())
        if not info.st_size:
            return cursor, False
        if cursor is None:
            cursor = observation.seed_cursor(binding['run_id'], binding['branch_id'], {'debug': source},
                epoch=binding['epoch'], at_end=False)
        bound = cursor['sources']['debug']
        identity = bootstrap._identity(stream)
        actual = source.stat()
        if (identity != [actual.st_dev, actual.st_ino] or observation._generation(actual) != bound['generation']
                or info.st_size < bound['offset']):
            raise RuntimeError('Startup source identity/generation/truncation boundary; no reset')
        end = info.st_size if until is None else until
        if not bound['offset'] <= end <= info.st_size:
            raise RuntimeError('Original finite startup/BOUND interval changed')
        captured = utc()
        milestone = False
        player = {} if startup_state is None else startup_state
        def ready():
            return player.get('phase') == 'READY' if startup_marker else milestone
        while cursor['sources']['debug']['offset'] < end:
            start = cursor['sources']['debug']['offset']
            stream.seek(start)
            window = stream.read(min(65536, end-start))
            complete = window.rfind(b'\n') + 1
            if not complete:
                if len(window) == 65536:
                    raise RuntimeError('Startup line exceeds the existing65536 byte budget; no cursor advance')
                return cursor, ready()  # Keep the finite unfinished tail unread; never reset/skip it.
            poll = observation.poll_logs(binding['run_id'], binding['branch_id'], {'debug': source}, cursor,
                max_records=200, max_bytes_per_source=complete, transport_capture=False)
            following = poll['next_cursor']['sources']['debug']
            after = source.stat()
            if (bootstrap._identity(stream) != identity or [after.st_dev, after.st_ino] != identity
                    or observation._generation(after) != bound['generation'] or after.st_size < info.st_size):
                raise RuntimeError('Startup source identity/generation/nontruncation changed during capture')
            if (not poll['gap'] and following['generation'] == bound['generation']
                    and poll['source_status']['debug']['status'] == 'PARTIAL_LINE'
                    and following['offset'] == start and not following['blocked']):
                return poll['next_cursor'], ready()
            if (poll['gap'] or following['generation'] != bound['generation']
                    or poll['source_status']['debug']['status'] != 'CURRENT'
                    or any(row.get('encoding_error') for row in poll['records'])
                    or not start < following['offset'] <= end):
                raise RuntimeError('Original bounded startup reader refused partial/changed source; preserve gap')
            selected = [row | {'generation': bound['generation']} for row in poll['records']
                if 'ck3rt_diag>' in row['raw'] or 'ck3diag>' in row['raw'] or row.get('telemetry') or any(word in row['raw'].lower() for word in
                    ('loading mod', 'loaded mod', 'pfa1', 'version:', 'bookmark', 'setting idler',
                     'initpostread', 'cached data', 'powerful vassals', 'initializ'))]
            milestone |= any('Completed generating game state from bookmark task' in row['raw'] for row in poll['records'])
            if startup_marker:
                for row in poll['records']:
                    _startup_player_row(player, row, bound['generation'])
            progress.write(json.dumps({'captured_finite_eof_utc': captured, 'identity': identity,
                'generation': bound['generation'], 'interval': [start, following['offset']],
                'finite_eof': end, 'records': selected, 'bookmark_generation_completed': milestone,
                'player_startup': deepcopy(player) if startup_marker else None, 'startup_ready': ready(),
                'public_cursor_written': False, 'private_cursor': poll['next_cursor'],
                'finite_unread_bytes': end-following['offset'], 'source_status': poll['source_status']}) + '\n')
            progress.flush()
            cursor = poll['next_cursor']
        return cursor, ready()

def trace_records(value, request, traces, *, generation=None):
    """Only actual returned source records; missing entry timing stays explicitly unknown."""
    records = list(value.get('records') or [])
    observation = value.get('observation') or value.get('current_observation') or {}
    records += observation.get('records') or []
    records += observation.get('transport_records') or []
    records += (value.get('transport') or {}).get('terminal_evidence',{}).get('records') or []
    for record in records:
        raw = record.get('raw','')
        actual_generation = record.get('generation', observation.get('log_generation'))
        if (record.get('source') != 'debug' or not actual_generation
                or generation is not None and actual_generation != generation
                or type(record.get('byte_offset')) is not int or record['byte_offset'] < 0
                or record.get('encoding_error')):
            continue
        telemetry = record.get('telemetry') or {}
        kind = telemetry.get('kind')
        fields = telemetry.get('fields') or {}
        entered = re.search(r'file: common/scripted_guis/ck3rt_transport_gui\.txt line: [0-9]+ '
            r'\(ck3rt_request_consume_gui:effect\): ck3rt_diag> v=6 stage=entered '
            r'epoch=(\d+(?:\.0+)?) id=(\d+(?:\.0+)?) action=(\d+(?:\.0+)?) '
            r'actor_hi=(\d+(?:\.0+)?) actor_lo=(\d+(?:\.0+)?) '
            r'player=(\d+) root=(\d+)$', raw)
        if entered:
            from observation import _integer
            values = [_integer(value) for value in entered.groups()]
            epoch, identity, action, high, low, player, root = values
            actor = (request.get('actor') or {}).get('id', 0)
            from transport import _actor_halves
            if (epoch != request['epoch'] or identity != request['request_id']
                    or action != request['action'] or (high,low) != ((0,0) if actor == 0 else _actor_halves(actor))
                    or player is None or root is None or not 0 < player < 2**32 or not 0 < root < 2**32):
                continue
            phase = 'entered'
        elif fields.get('epoch')==str(request['epoch']) and fields.get('req')==str(request['request_id']):
            phase = {'ack':'ACK','state':'state','complete':'complete'}.get(kind)
        elif re.search(r'ck3rt_diag> v=5 stage=staged epoch='+str(request['epoch'])+r' id='+str(request['request_id'])+r'(?:\s|$)',raw):
            phase = 'staged'
        else:
            phase = None
        if phase:
            if phase == 'entered' and traces.get(phase, {}).get('status') == 'NOT_OBSERVED':
                traces.pop(phase)
            traces.setdefault(phase,{'status':'OBSERVED_DIAGNOSTIC' if phase == 'entered' else 'OBSERVED',
                'raw':raw,'source':record.get('source'),
                'generation':actual_generation,'byte_offset':record.get('byte_offset'),
                'observed_at_utc':record.get('observed_at_utc'),'file_mtime_utc':record.get('file_mtime_utc'),
                'engine_stamp':raw[1:9] if raw.startswith('[') else None})
            if phase == 'entered':
                try:
                    age = (datetime.fromisoformat(record['observed_at_utc'])-
                           datetime.fromisoformat(request['submitted_at_utc'])).total_seconds()
                    traces[phase].update(capture_age_from_original_submission_seconds=age,
                                         late_for_five_seconds=not 0 <= age <= 5,
                                         semantic_eligibility=False)
                except (KeyError,TypeError,ValueError):
                    traces[phase].update(capture_age='UNREADABLE',semantic_eligibility=False)
    traces.setdefault('entered',{'status':'NOT_OBSERVED',
        'boundary':'Separate entered producer exists in new v2 material; ACK is not entered'})

def prepare_technical(profile, binding, generation, call, health, receipt,
                      clock=time.monotonic, sleep=time.sleep, capture=None):
    """Named future caller: actual cli.dispatch adapter, after creation/BOUND, before closing."""
    status = call('cold_status')
    launch = status.get('launch') or {}
    if (status.get('status')!='RUNNING' or status.get('non_input_at_sample') is not True
            or launch.get('native_exit') is not None
            or any(launch.get(k)!=v for k,v in binding['launch'].items())):
        raise RuntimeError('Future nonclosing exact owner required; original spent close cannot warm up')

    def check_source():
        health()
        value = call('observe')
        view = value.get('observation') or {}
        if (view.get('run_id')!=binding['run_id'] or view.get('branch_id')!=binding['branch_id']
                or view.get('epoch')!=binding['epoch'] or view.get('log_generation')!=generation
                or value.get('source_status',{}).get('debug',{}).get('status')!='CURRENT'):
            raise RuntimeError('Readiness source/profile/generation differs from original binding')

    def probe(label):
        health()
        started = clock()
        request = None
        traces = {'entered':{'status':'NOT_OBSERVED'}}
        try:
            value = call('probe')
            request = value['request']
            traces['publication'] = {'submitted_at_utc':request['submitted_at_utc'],
                                     'host_call_seconds':clock()-started}
            deadline = started+30  # Publication time consumes this original interval too.
            while clock()<deadline:
                health()
                value = call('reconcile')
                trace_records(value,request,traces,generation=generation)
                if capture is not None:
                    captured = capture.read()
                    trace_records(captured,request,traces,generation=generation)
                    receipt('diagnostic_capture', {**captured['capture'],'records':captured['records']})
                terminal = value.get('transport') or {}
                if terminal.get('phase')=='complete':
                    if terminal['request_id']!=request['request_id']:
                        raise RuntimeError('Settled completion belongs to another request')
                    receipt(label,{'request':request,'phases':traces,'host_elapsed_seconds':clock()-started})
                    return request
                if terminal.get('phase') in {'unknown','rejected'}:
                    raise RuntimeError('Original request refused/UNKNOWN; no subsequent probe')
                sleep(.1)
            raise RuntimeError('Original normal thirty-second limit elapsed; no retry')
        except Exception as error:
            receipt(label+'_failure',{'request':request,'phases':traces,
                'host_elapsed_seconds':clock()-started,
                'failure':{'type':type(error).__name__,'message':str(error)}})
            raise

    check_source()
    warmup = probe('technical_warmup')
    check_source()
    fresh = probe('fresh_technical')
    if fresh['request_id']<=warmup['request_id']:
        raise RuntimeError('Fresh technical request must be distinct, not a warmup replay')
    # Actual public validator retains this fresh request's original source/interval.
    qualified = call('owned_domain_qualify')
    receipt('technical_qualification',qualified)
    return qualified

def check_held(api, process, expected):
    created=api.creation_time(process)
    if type(created) is not int or created!=expected['created_filetime']:
        raise RuntimeError('Original held process creation changed; no startup or rebinding')
    if not api.running(process):
        raise RuntimeError('STARTUP_TERMINAL: exact same-creation retained handle signaled; no publication')
    cold_start._identity(api,process,expected)
    if api.process_binding(process)!=(expected['pid'],expected['session']):
        raise RuntimeError('Original held PID/session changed; no startup')

OLD_CHECK = '''                health()
                if stopped():
                    raise RuntimeError('STARTUP_NOT_OBSERVED: explicit preparation stop')
                image, created = api.identity(process)
                if (ntpath.normcase(image) != ntpath.normcase(expected['exe'])
                        or created != expected['created_filetime']
                        or api.process_binding(process) != (expected['pid'], expected['session'])
                        or not api.running(process)):
                    raise RuntimeError('Original held process identity/terminal boundary; no publication')'''

NEW_CHECK = '''                if stopped():
                    raise RuntimeError('STARTUP_NOT_OBSERVED: explicit preparation stop')
                health()
                check_held(api,process,expected)'''

def fixed_preparation(startup, route=None):
    text=inspect.getsource(startup.live_preparation)
    if text.count(OLD_CHECK)!=1:
        raise ValueError('actual held startup source seam changed; no alternate guard')
    text=text.replace(OLD_CHECK,NEW_CHECK)
    namespace=dict(vars(startup),check_held=check_held)
    if route is not None:
        anchor='            yield scope, check'
        if text.count(anchor)!=1:raise ValueError('actual admission seam changed')
        text=text.replace(anchor,"            check.admit = lambda: held_current(api,process,scope,loaded['_sources']['debug'])\n"+anchor)
        namespace['held_current']=lambda api,process,scope,source:route.current(api,process,scope,source,operation='prebind')
    exec(compile(text,str(Path(__file__).resolve())+':held-preparation','exec'),namespace)
    return SimpleNamespace(**namespace)

marker=SimpleNamespace(configure_windows=configure_windows,emit_marker=emit_marker)

def helper_namespace():
    return {name:globals()[name] for name in ('utc','put','read','identity','boundary_helper','configure_windows','emit_marker')}

def adapted(function,changes,**context):
    text=inspect.getsource(function)
    for before,after,count in changes:
        if text.count(before)!=count:raise ValueError('normal shared function seam changed: '+before)
        text=text.replace(before,after)
    namespace=dict(function.__globals__,**context)
    exec(compile(text,function.__code__.co_filename+':normal-prepared','exec'),namespace)
    return namespace[function.__name__]

def startup_functions():
    """Load only explicit pure symbols from the normal startup library; never its archived imports."""
    path=ROOT/'_local/runtime-mcp/background-control/integration-fix/pfa1-startup-handoff-20261014/startup.py'
    tree=ast.parse(path.read_text(encoding='utf-8-sig'))
    nodes=[n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.ClassDef)) and n.name!='prepare_technical']
    constants=[n for n in tree.body if isinstance(n,ast.Assign) and isinstance(n.targets[0],ast.Name) and n.targets[0].id in ('ROUTE','IDS','LAUNCH','PRODUCER')]
    namespace=dict(globals(),__file__=str(path),cli=__import__('cli'),ntpath=__import__('ntpath'),
        accepted_reader=SimpleNamespace(drain_startup=drain_startup,save=put))
    exec(compile(ast.Module(body=constants+nodes,type_ignores=[]),str(path),'exec'),namespace)
    return SimpleNamespace(**namespace)


def creation_outcome(value,selected,*,status_read=False):
    launch=value.get('launch');boot=value.get('bootstrap')
    if not isinstance(selected,dict) or not isinstance(launch,dict) or not isinstance(boot,dict):
        return {'kind':'UNRESOLVED','raw':value}
    owner=boot.get('owner');attempt=launch.get('desktop')
    if (not isinstance(owner,dict) or not re.fullmatch(r'ck3rt_[0-9a-f]{32}',str(attempt))
            or owner.get('attempt')!=attempt or owner.get('user_dir')!=selected['root']
            or owner.get('exe')!=launch.get('exe')
            or launch.get('exe')!=cold_start.executable(json.loads(selected['binding']['profile'])['cold_start']['exe'])
            or boot.get('binding')!=selected['binding'] or boot.get('input')!=selected['entry']
            or launch.get('userdata')!={'id':selected['domain'],'root':selected['root'],'identity':selected['root_identity']}
            or launch.get('native_world')!={'spec':selected['entry'],'binding':selected['binding']}):
        return {'kind':'UNRESOLVED','raw':value}
    if (value.get('status')=='FAILED_NO_PROCESS' and launch.get('phase')=='FAILED_NO_PROCESS'
            and launch.get('process_created') is False and cold_start._terminal(launch)
            and not any(key in launch for key in ('pid','tid','created_filetime'))):
        return {'kind':'NO_PROCESS','owner':owner,'launch':launch,'raw':value}
    if (launch.get('process_created') is not True or launch.get('phase') not in {'PROCESS_CREATED','EXITED'}
            or any(key in launch for key in ('error','cleanup_pending','cleanup_errors'))
            or not all(key in launch for key in LAUNCH)):
        return {'kind':'UNRESOLVED','raw':value}
    try:
        contract.identity({key:launch[key] for key in contract.IDENTITY})
        if type(launch['tid']) is not int or not 0<launch['tid']<2**32:raise ValueError('incomplete creation thread')
    except (TypeError,ValueError):return {'kind':'UNRESOLVED','raw':value}
    released=(value.get('status')=='PROCESS_CREATED' and launch['phase']=='PROCESS_CREATED'
              and (launch.get('owned_observation') or {}).get('state')=='RELEASED')
    if not released and value.get('status') not in {'UNKNOWN','PROCESS_CREATED','RUNNING','EXITED'}:
        return {'kind':'UNRESOLVED','raw':value}
    return {'kind':'PROCESS' if released else 'RECOVERY_ONLY','owner':owner,'launch':launch,
        'binding':{key:launch[key] for key in LAUNCH},'raw':value}

def recover_creation(decision,selected,call):
    recovered=creation_outcome(call('creation-recovery-status','cold_status'),selected,status_read=True)
    original=((decision.get('raw') or {}).get('launch') or {}).get('desktop')
    if original is not None and (recovered.get('owner') or {}).get('attempt')!=original:
        return {'kind':'UNRESOLVED','error':'original-effect status belongs to another attempt'}
    if recovered['kind']=='PROCESS':recovered['kind']='RECOVERY_ONLY'
    return recovered

def matching(value,request):
    if type(value) is not dict or any(value.get(k)!=request[k] for k in (*IDS,'request_id','action')):
        raise ValueError('read-only probe has a missing/foreign request identity')

def validate_result(request,terminal,context,generation):
    matching(terminal,request)
    if (terminal.get('phase')!='complete' or terminal.get('ack_seen') is not True
            or terminal.get('execution_status')!='transport_probe_complete'):
        raise ValueError('read-only probe lacks the actual ACK and complete result')
    if any(request.get(k)!=context[k] for k in IDS) or request.get('action')!=0:
        raise ValueError('read-only probe world/branch/epoch differs')
    source,final=terminal.get('source_capture'),terminal.get('terminal_evidence')
    if type(source) is not dict or type(final) is not dict:
        raise ValueError('read-only probe source/terminal capture is missing')
    view=observation.fold_observation(source,request_binding=request)
    view=observation.fold_observation(final,prior=view,request_binding=request)
    identity=view.get('identity_probe',{})
    if (view.get('log_generation')!=generation or view.get('capture_eligible') is not True
            or view.get('identity_verified') is not True or view.get('terminal_verified') is not True
            or view.get('terminal_phase')!='complete' or view.get('live_available') is not True
            or view.get('stale') is not False or view.get('identity_conflicts')
            or identity.get('same_character') is not True or not view.get('typed_fields',{}).get('game_date')):
        raise ValueError('read-only probe state is stale, incomplete or from another source/actor')
    return {'kind':'READ_ONLY_PROBE_COMPLETE','request':request,'transport':terminal,'observation':view}


def _runtime_root(profile):
    import cli
    if not isinstance(profile,str) or not cli.PROFILE_ID.fullmatch(profile):raise cli.Refused('named owned profile required')
    return cli.SESSIONS/(profile+'.owned-runtime')


def _spec(profile,mode,workflow):
    import cli
    if mode!='silent_managed' or workflow not in WORKFLOWS:
        raise cli.Refused('explicit silent_managed and a supported fixed workflow required; no client commands or catalog selector')
    loaded=cli._load_profile(profile)
    cold=loaded.get('cold_start') or {}
    if cold.get('owned_userdata') is not True or not bootstrap.is_pfa1_world(cold.get('native_world')):
        raise cli.Refused('managed read requires an explicit supported owned PFA1 native-world profile')
    cli._catalog_surface('mod_test_list',profile,{})  # Same static catalog validator; no reservation or request.
    if workflow in (PFA1_WORKFLOW,PFA1_MODEL_WORKFLOW,PFA1_NATIVE_WORKFLOW):
        from mod_test_dispatch import is_pfa1_entry,is_pfa1_fixture
        for test_id,validate in ((PFA1_WORKFLOW,is_pfa1_entry),('pfa1.fixture.prepare',is_pfa1_fixture)):
            if not validate(cli._load_mod_test(loaded,test_id,{})):
                raise cli.Refused('fixed PFA1 entry/fixture catalog contract differs')
        if workflow==PFA1_MODEL_WORKFLOW:
            from mod_test_dispatch import PFA1_MODEL_TEST_ID,is_pfa1_model
            if not is_pfa1_model(cli._load_mod_test(loaded,PFA1_MODEL_TEST_ID,{})):
                raise cli.Refused('fixed PFA1 event-model qualification catalog differs')
        if workflow==PFA1_NATIVE_WORKFLOW:
            from mod_test_dispatch import PFA1_NATIVE_REPORT_TEST_ID,is_pfa1_native_report
            if not is_pfa1_native_report(cli._load_mod_test(loaded,PFA1_NATIVE_REPORT_TEST_ID,{})):
                raise cli.Refused('fixed native PFA1 candid-report catalog differs')
    raw=(cli.PROFILES/(profile+'.json')).read_bytes()
    return loaded,{'v':1,'profile':profile,'profile_sha256':hashlib.sha256(raw).hexdigest(),
        'mode':mode,'workflow':workflow,'game_hiding_policy':POLICY}


def _imports():
    paths=[ROOT/'_local/runtime-mcp/background-control/integration-fix'/part for part in (
        'startup-role-import-fix-20261016','pfa1-classified-admission-20261014','pfa1-observer-pump-20261014',
        'callback-pump-retirement-fix-20261016')]
    for path in reversed(paths):
        if str(path) not in sys.path:sys.path.insert(0,str(path))
    import parent,admission,retirement,pump
    return parent,admission,retirement,pump


def _runtime_sources():
    """Only the real normal execution dependencies; archived generators are preparation-only."""
    import cli,server,bridge,mod_test_dispatch,actions
    parent,admission,retirement,pump=_imports()
    import bindings
    modules=(sys.modules[__name__],cli,server,parent,admission,retirement,pump,contract,bootstrap,cold_start,bindings,bridge,mod_test_dispatch,actions)
    sources={str(Path(module.__file__).resolve()):hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest() for module in modules}
    asset=ROOT/'mods/ck3rt_runtime/common/on_action/ck3rt_startup_witness.txt'
    sources[str(asset.resolve())]=hashfu(asset.read_bytes())
    return sources


def _runtime_functions():
    parent,admission,retirement,pump=_imports()
    import cli,server,bindings,bridge,actions
    value=bindings.normal_functions((sys.modules[__name__],cli,server,parent,admission,retirement,pump,contract,bootstrap,cold_start,bindings,bridge,actions))
    for name in ('owned_session_prepare','owned_session_run','owned_session_result','owned_session_settle'):
        registered=server.mcp._tool_manager._tools[name].fn
        if inspect.unwrap(registered) is not inspect.unwrap(getattr(server,name)):
            raise ValueError('normal public tool registry differs from loaded function: '+name)
    return value


def _role_modules(role):
    """Worker dependencies only; never load the public factory, parent or MCP registry."""
    if role not in ('helper','observer'):raise ValueError('unsupported normal role')
    normal=ROOT/'_local/runtime-mcp/background-control/integration-fix'
    for name in ('startup-role-import-fix-20261016','pfa1-classified-admission-20261014','pfa1-observer-pump-20261014','pfa1-field-contract-integration-20261014'):
        path=str(normal/name)
        if path not in sys.path:sys.path.insert(0,path)
    import bindings,mod_test_dispatch
    modules=(sys.modules[__name__],bootstrap,cold_start,observation,contract,bindings,mod_test_dispatch)
    if role=='observer':
        import admission,pump,observer_phase_timing  # Actual observer dependencies, no control-plane imports.
        modules+=(admission,pump,observer_phase_timing)
    return modules


def _role_code(role):
    modules=_role_modules(role);bindings=next(module for module in modules if module.__name__=='bindings')
    if marker.configure_windows is not configure_windows or marker.emit_marker is not emit_marker:
        raise ValueError('normal role helper executing function aliases changed')
    return {'v':1,'role':role,'sources':{str(Path(module.__file__).resolve()):hashfu(Path(module.__file__).read_bytes()) for module in modules},
        'functions':bindings.normal_functions(modules)}


def _role_file(path,limit=1<<20):
    path=bootstrap._plain(Path(path));before=path.stat()
    with path.open('rb') as stream:
        raw=stream.read(limit+1);identity=bootstrap._identity(stream)
    after=path.stat()
    if (len(raw)>limit or identity!=[before.st_dev,before.st_ino] or identity!=[after.st_dev,after.st_ino]
            or before.st_size!=after.st_size or before.st_mtime_ns!=after.st_mtime_ns or len(raw)!=after.st_size):
        raise ValueError('normal role input changed/oversized during bounded read')
    return raw,identity


def _worker_context(root,profile_path,domain,binding):
    raw,identity=_role_file(domain.path)
    return {'v':1,'runtime_identity':bootstrap.directory_identity(root),'profile_path':str(profile_path.resolve()),
        'domain_path':str(domain.path.resolve()),'domain_identity':identity,'domain_sha256':hashfu(raw),
        'allocation_profile':domain.record['profile'],'binding':deepcopy(binding)}


def _prepared_role(role,run):
    """Validate the original prepared role and selected material without a control-plane import."""
    if role not in ('helper','observer'):raise ValueError('unsupported normal role')
    run=bootstrap._plain(Path(run).resolve(),directory=True);root=run.parent
    profile=root.name.removesuffix('.owned-runtime')
    if (root.parent!=ROLE_T6.resolve()/'sessions' or root.name!=profile+'.owned-runtime'
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}',profile) or not re.fullmatch('run-ck3rt_[0-9a-f]{32}',run.name)):
        raise ValueError('foreign normal worker root')
    manifest=json.loads(_role_file(root/'manifest.json')[0]);context=manifest.get('worker_context') or {}
    expected_keys={'v','runtime_identity','profile_path','domain_path','domain_identity','domain_sha256','allocation_profile','binding'}
    if (manifest.get('runtime_version')!=RUNTIME_VERSION or manifest.get('v')!=1 or manifest.get('profile')!=profile
            or manifest.get('mode')!='silent_managed' or manifest.get('workflow') not in WORKFLOWS
            or manifest.get('game_hiding_policy')!=POLICY or set(context)!=expected_keys or context.get('v')!=1
            or context['runtime_identity']!=bootstrap.directory_identity(root)
            or context['profile_path']!=str((ROLE_T6/'profiles'/(profile+'.json')).resolve())
            or context['domain_path']!=str((ROLE_T6/'sessions'/(profile+'.userdata.json')).resolve())):
        raise ValueError('normal role preparation/profile/root context changed')
    raw,_=_role_file(context['profile_path'],16384);profile_value=json.loads(raw)
    world=profile_value.get('cold_start',{}).get('native_world')
    if (hashfu(raw)!=manifest.get('profile_sha256') or profile_value.get('cold_start',{}).get('owned_userdata') is not True
            or not bootstrap.is_pfa1_world(world) or bootstrap.validate_native_world(world)['intent']!=run.name.removeprefix('run-')):
        raise ValueError('original normal role profile bytes/world changed')
    code=_role_code(role)
    if code!=manifest.get('worker_contracts',{}).get(role):raise ValueError('original role executing functions/Source changed')
    if any(manifest['sources'].get(path)!=sha for path,sha in code['sources'].items()):
        raise ValueError('role Source differs from the full original parent binding')
    if set(manifest.get('programs',{}))!={'observer.py','observer-backend.py','observer-faults.json'}:
        raise ValueError('original normal role program inventory changed')
    programs={name:_role_file(root/name)[0] for name in manifest['programs']}
    for name,wanted in manifest['programs'].items():
        if hashfu(programs[name])!=wanted:raise ValueError('original normal role program changed: '+name)
    raw,identity=_role_file(context['domain_path'])
    if identity!=context['domain_identity'] or hashfu(raw)!=context['domain_sha256']:
        raise ValueError('original normal role material record changed')
    domain=bootstrap.OwnedDomain(context['domain_path'])
    if (domain.record!=json.loads(raw) or domain.record['profile_id']!=profile or domain.record['profile']!=context['allocation_profile']
            or domain.record.get('rendering_contract')!=manifest.get('rendering') or domain.entry_spec!=world):
        raise ValueError('original normal role material/profile association changed')
    selected=contract.read_selection(run)
    if (selected['binding']!=context['binding'] or selected['domain']!=domain.record['id'] or selected['profile']!=profile
            or selected['entry']!=world or selected['root']!=str(domain.root) or selected['root_identity']!=domain.record['directories']['']
            or selected.get('game_hiding',{}).get('rendering')!=manifest['rendering']):
        raise ValueError('original normal role selection/material changed')
    settings,identity=_role_file(domain.root/'pdx_settings.txt',65536)
    original=domain.record['files']['pdx_settings.txt']
    if identity!=original['identity'] or len(settings)!=original['bytes'] or hashfu(settings)!=original['sha256']:
        raise ValueError('original selected role settings object/bytes changed')
    plan=json.loads(_role_file(run/'plan.json',16384)[0]);deadline=plan.get('startup_deadline_monotonic')
    if type(deadline) not in (int,float) or not 0<time.monotonic()<deadline<float('inf'):
        raise ValueError('original normal role startup deadline expired; no new window')
    return root,manifest,programs


def _prepare_runtime_v1(profile,*,mode,workflow='read_only'):
    """Explicit compiler/material step, no Native or game process. Never modifies an old package."""
    import cli
    with cli._profile_lock(profile):
        loaded,spec=_spec(profile,mode,workflow);root=_runtime_root(profile)
        if root.exists():raise cli.Refused('prepared runtime already exists; preserve it, no replacement')
        _imports()
        import collector
        code=collector.source(frontier=True,recording_policy=contract.ACCEPTED_PREFIX_POLICY,
            readiness_policy=contract.PREPARATION_READINESS_POLICY,cadence_policy=contract.CONTINUOUS_CAPTURE_POLICY,
            business_policy=contract.BUSINESS_POLICY,creation_policy=contract.CREATION_POLICY,
            control_policy=contract.CONTROL_POLICY,business_scope_policy=contract.CAPTURE_CONTINUITY_POLICY)
        backend='\n\n'.join(inspect.getsource(getattr(collector.accepted.pump,name)) for name in ('ProcessImages','pump_messages'))
        compile(backend,'normal-owned-observer-backend','exec');compile(code,'normal-owned-observer','exec')
        sources=_runtime_sources();functions=_runtime_functions()
        prepared=cli._prepare_owned_domain(profile,loaded,rendering_selection=
            bootstrap.WINDOWED_DX11_SELECTIONS[loaded['cold_start']['native_world']['game_version']])
        spec['rendering']=deepcopy(prepared['userdata']['rendering_contract'])
        root.mkdir(parents=True,exist_ok=False)
        for name,value in (('observer.py',code),('observer-backend.py',backend)):
            with (root/name).open('x',encoding='utf-8',newline='\n') as stream:stream.write(value)
        put(root/'observer-faults.json',{**collector.FAULTS,'owned callback reentrancy; delivery order incomplete':'coverage'})
        manifest={**spec,'runtime_version':RUNTIME_VERSION,'sources':sources,'functions':functions,'prepared_at_utc':utc(),
            'programs':{name:hashlib.sha256((root/name).read_bytes()).hexdigest() for name in ('observer.py','observer-backend.py','observer-faults.json')},
            'helper_functions':{name:{'filename':fn.__code__.co_filename,'sha256':hashlib.sha256(marshal.dumps(fn.__code__,2)).hexdigest()} for name,fn in helper_namespace().items()},
            'normal_startup_source':str(ROOT/'_local/runtime-mcp/background-control/integration-fix/pfa1-startup-handoff-20261014/startup.py')}
        manifest['sources'][manifest['normal_startup_source']]=hashlib.sha256(Path(manifest['normal_startup_source']).read_bytes()).hexdigest()
        loaded=cli._load_profile(profile)
        manifest['worker_context']=_worker_context(root,cli.PROFILES/(profile+'.json'),loaded['_domain'],cli._initial_binding(profile,loaded))
        manifest['worker_contracts']={role:_role_code(role) for role in ('helper','observer')}
        for role in manifest['worker_contracts'].values():
            for path,sha in role['sources'].items():
                if path in manifest['sources'] and manifest['sources'][path]!=sha:
                    raise ValueError('role Source changed during normal preparation')
                manifest['sources'][path]=sha
        put(root/'manifest.json',manifest)
        return {'operation':'owned_session_prepare','status':'SOURCE_PREPARED','profile':profile,
            'runtime':str(root),'manifest':manifest,'Native':'NOT_CONSTRUCTED','runtime_verified':False}


def prepared_runtime(profile,*,mode='silent_managed',workflow='read_only'):
    import cli
    root=_runtime_root(profile);manifest=read(root/'manifest.json')
    if manifest.get('runtime_version')==CANONICAL_RUNTIME_VERSION:
        return _prepared_runtime_v2(profile,mode=mode,workflow=workflow,root=root,manifest=manifest)
    _,spec=_spec(profile,mode,workflow)
    if manifest.get('runtime_version')!=RUNTIME_VERSION or any(manifest.get(key)!=value for key,value in spec.items()):
        raise cli.Refused('normal prepared runtime/profile/spec changed; no execution')
    for path,wanted in manifest['sources'].items():
        if hashfu(Path(path).read_bytes())!=wanted:raise cli.Refused('prepared normal source changed: '+path)
    if _runtime_functions()!=manifest.get('functions'):
        raise cli.Refused('normal executing functions differ from original preparation')
    for name,wanted in manifest['programs'].items():
        if name not in ('observer.py','observer-backend.py','observer-faults.json') or hashfu((root/name).read_bytes())!=wanted:
            raise cli.Refused('prepared observer program changed')
    domain=cli._load_profile(profile).get('_domain')
    if domain is None or domain.record.get('rendering_contract')!=manifest.get('rendering'):
        raise cli.Refused('original selected normal rendering material changed; no migration')
    if (manifest.get('worker_context')!=_worker_context(root,cli.PROFILES/(profile+'.json'),domain,cli._initial_binding(profile,cli._load_profile(profile)))
            or manifest.get('worker_contracts')!={role:_role_code(role) for role in ('helper','observer')}):
        raise cli.Refused('normal prepared worker code/context changed')
    return root,manifest


def hashfu(raw):return hashlib.sha256(raw).hexdigest()


def spawn(api,run,role,desktop):
    """Existing normal hidden worker CreateProcess path, now at the stable product entry."""
    import subprocess
    if role not in ('helper','observer'):raise ValueError('unsupported normal owned role')
    startup=cold_start.STARTUPINFOEXW();startup.startup.cb=C.sizeof(cold_start.STARTUPINFOW)
    startup.startup.desktop='WinSta0\\'+desktop
    process=cold_start.PROCESS_INFORMATION()
    argv=[sys.executable,'-s','-B','-X','utf8',str(Path(__file__).resolve()),'--role',role,'--output',str(run)]
    put(run/(role+'-command.json'),{'argv':argv,'desktop':desktop,'at_utc':utc(),'creator_pid':api.k32.GetCurrentProcessId()})
    api.checked(api.k32.CreateProcessW(sys.executable,C.create_unicode_buffer(subprocess.list2cmdline(argv)),None,None,False,
        0x08000000,None,str(ROOT),C.byref(startup),C.byref(process)),'normal owned '+role)
    handle=api.own(process.process,api.k32.CloseHandle);api.own(process.thread,api.k32.CloseHandle)
    value={**identity(api,handle),'tid':process.tid,'desktop':desktop};put(run/(role+'-created.json'),value)
    return handle,value


def role_main(role,run):
    """Execute only a selected normal prepared program; no review connector is imported."""
    run=Path(run).resolve();root,manifest,programs=_prepared_role(role,run)
    with (run/(role+'.stdout.txt')).open('x',encoding='utf-8') as out,(run/(role+'.stderr.txt')).open('x',encoding='utf-8') as err,\
            __import__('contextlib').redirect_stdout(out),__import__('contextlib').redirect_stderr(err):
        result={'exit':1}
        try:
            if role=='helper':value=boundary_helper(run)
            elif role=='observer':
                env=_observer_environment(root,json.loads(programs['observer-faults.json']))
                sys.argv=[str(root/'observer.py'),'--output',str(run)]
                exec(compile(programs['observer-backend.py'],str(root/'observer-backend.py'),'exec'),env)
                exec(compile(programs['observer.py'],str(root/'observer.py'),'exec'),env);value={}
            else:raise ValueError('unsupported normal role')
            result={'exit':0,'value':value}
        except SystemExit as error:result={'exit':error.code if type(error.code) is int else (0 if error.code is None else 1),'error':repr(error)}
        except BaseException as error:traceback.print_exc();result={'exit':1,'error':repr(error)}
        result['ended_utc']=utc();put(run/(role+'-result.json'),result);return result['exit']


def observer_environment(root):
    """The selected observer's real definition environment; preparing it does not execute capture."""
    return _observer_environment(Path(root),read(Path(root)/'observer-faults.json'))


def _observer_environment(root,faults):
    modules=_role_modules('observer')
    admission=next(module for module in modules if module.__name__=='admission')
    pump=next(module for module in modules if module.__name__=='pump')
    env=dict(globals(),__file__=str(root/'observer.py'),__name__='__main__',
        TypedFacts=admission.TypedFacts,deepcopy=deepcopy,OWNED_REVISION=contract.FRONTIER_REVISION,
        OWNED_LIMITS=contract.SURFACE_LIMITS,read_selection=contract.read_selection,
        identity_failure=pump.identity_failure,OWNED_FAULTS=faults)
    for name in ('OwnedReceiver','SurfaceReceiver','BaselineReceiver','FrontierReceiver'):env[name]=getattr(pump,name)
    return env


def _read_workflow(call,context,generation,*,clock=None,sleep=None):
    from datetime import timedelta
    clock=clock or (lambda:datetime.now(timezone.utc));sleep=sleep or time.sleep
    submitted=call('probe')
    request=submitted.get('request')
    if submitted.get('probe_submitted') is not True or submitted.get('action')!=0 or type(request) is not dict:
        raise ValueError('the sole managed read probe was not submitted; no replay')
    matching(request,request)
    if request['action']!=0 or any(request.get(key)!=context[key] for key in IDS):raise ValueError('managed read publication binding differs')
    origin=datetime.fromisoformat(request['submitted_at_utc']);deadline=origin+timedelta(seconds=30)
    while origin<=clock()<deadline:
        value=call('reconcile')
        if not origin<=clock()<deadline:raise TimeoutError('original managed request30 expired during readback')
        terminal=value.get('transport') or {}
        if terminal.get('phase')=='idle':terminal=terminal.get('last_result') or {}
        matching(terminal,request)
        if terminal.get('phase')=='complete':return validate_result(request,terminal,context,generation)
        if terminal.get('phase') not in ('submitted','received'):raise ValueError('managed read refused/UNKNOWN; original request retained')
        sleep(.05)
    raise TimeoutError('original managed request30 spent; no subsequent probe')


def _public_workflow_call(route,startup,profile,context,dispatch,operation,**parameters):
    parent,_,_,_=_imports()
    if operation=='mod_script_test_run':
        import cli
        with cli._mod_run_entry(profile,parameters.get('test_id'),parameters.get('arguments'),parameters.get('expected_previous_attempt')):
            return cli._mod_run_before_admission(profile,parameters,
                lambda:route.call(startup,profile,context,operation,dispatch,**parameters))
    return parent.public_read_call(route,startup,profile,context,operation,dispatch,time.monotonic(),**parameters)


def _pfa1_workflow(call,context,generation,*,clock=None,sleep=None):
    baseline=_read_workflow(call,context,generation,clock=clock,sleep=sleep)
    fields=baseline['observation']['typed_fields']
    eligible,control=fields.get('pfa1_eligible_count'),fields.get('pfa1_seed_control')
    if (type(fields.get('pfa1_dirty_count')) is not int or fields['pfa1_dirty_count']!=0
            or fields.get('pfa1_fixture_claimed') is not False or type(eligible) is not int or eligible<0
            or type(control) not in (int,float) or not 0<=control<=100):
        raise ValueError('fixed PFA1 initialization requires a clean unclaimed fresh scenario; no repair/replay')
    result={'kind':'PFA1_INITIALIZATION_ONLY','baseline':baseline,'preparation':None,'business':{'status':'NOT_RUN'}}
    previous=None
    def run(test_id):
        value=call('mod_script_test_run',test_id=test_id,arguments={},expected_previous_attempt=previous)
        execution=value.get('execution') or {};selected=execution.get('selection') or {};bound=execution.get('context') or {}
        if (value.get('status')!='DONE' or execution.get('phase')!='DONE' or value.get('stage')!='done'
                or selected.get('test_id')!=test_id or selected.get('arguments')!={} or selected.get('dispatch_id')!=3
                or any((bound.get('binding') or {}).get(key)!=context[key] for key in IDS)
                or bound.get('generation')!=generation or not re.fullmatch('[0-9a-f]{32}',execution.get('attempt_id',''))):
            raise ValueError('fixed PFA1 consumer refused/incomplete/UNKNOWN or from another world/source; no replay')
        return value
    if eligible!=1 or control>=75:
        result['preparation']=run('pfa1.fixture.prepare')
        if result['preparation'].get('check',{}).get('status')!='PASSED':return result
        previous=result['preparation']['execution']['attempt_id']
    result['business']=run(PFA1_WORKFLOW)
    return result


def _pfa1_model_workflow(call,context,generation,*,clock=None,sleep=None):
    """Same-game initialization then real pending-event qualification; never Select."""
    from mod_test_dispatch import PFA1_MODEL_TEST_ID
    initialized=_pfa1_workflow(call,context,generation,clock=clock,sleep=sleep)
    result={'kind':'PFA1_LOCAL_REPORT_MODEL_QUALIFICATION','initialization':initialized,
        'qualification':{'status':'NOT_RUN'},'local_report':{'status':'NOT_RUN'},
        'court':{'status':'NOT_RUN','role_qualification':'UNKNOWN'},'semantic_selection_authority':False}
    business=initialized['business']
    if business.get('check',{}).get('status')!='PASSED':return result
    pending=_read_workflow(call,context,generation,clock=clock,sleep=sleep)
    result['pending']=pending;fields=pending['observation']['typed_fields']
    result['court']['role_qualification']='SAME_ACTOR' if fields.get('pfa1_court_is_actor') is True else 'NOT_QUALIFIED'
    original=business['execution'].get('validation',{}).get('after',{}).get('typed_fields',{})
    if any(key not in original or fields.get(key)!=original[key] for key in
            ('pfa1_county_id','pfa1_holder_id','pfa1_generation','player_character','root_character')):
        result['qualification']={'status':'INITIALIZED_CASE_OR_ACTOR_CHANGED'};return result
    if (fields.get('pfa1_active_present') is not True or fields.get('pfa1_phase')!=1
            or fields.get('pfa1_holder_id')!=fields.get('player_character',{}).get('id')
            or fields.get('pfa1_reported_present') is not False or fields.get('pfa1_deferred') is not False
            or fields.get('pfa1_event_nonce_present') is not True):
        result['qualification']={'status':'UNQUALIFIED_PENDING_CONTEXT'};return result
    value=call('mod_script_test_run',test_id=PFA1_MODEL_TEST_ID,arguments={},
        expected_previous_attempt=business['execution']['attempt_id'])
    execution=value.get('execution') or {};selected=execution.get('selection') or {};bound=execution.get('context') or {}
    if (value.get('status')!='DONE' or execution.get('phase')!='DONE'
            or selected.get('test_id')!=PFA1_MODEL_TEST_ID or selected.get('arguments')!={}
            or selected.get('dispatch_id')!=3 or bound.get('generation')!=generation
            or any((bound.get('binding') or {}).get(key)!=context[key] for key in IDS)):
        raise ValueError('original event-model run incomplete/foreign/UNKNOWN; no replay: '+repr({
            'status':value.get('status'),'phase':execution.get('phase'),'error':value.get('error'),
            'check_errors':value.get('check',{}).get('errors')}))
    result['qualification']={'status':'NOT_OBSERVED','attempt':value}
    if value.get('check',{}).get('status')=='PASSED':
        after=(execution.get('validation') or {}).get('after') or {}
        observed=after.get('typed_fields',{})
        if observed.get('pfa1_model_three') is True and observed.get('pfa1_model_valid_seen') is True:
            age=(value.get('present_sample_age') or {}).get('after') or {}
            if (age.get('stale') is not False or type(age.get('age_seconds')) not in (int,float)
                    or not 0<=age['age_seconds']<=5):
                raise ValueError('event-model normal after validation is no longer fresh; no selection authority')
            result['qualification']['status']='MODEL_AND_VALID_OBJECT_OBSERVED'
    result['local_report']['reason']='unique intended option and issued-before-claim/Select not engine-qualified'
    result['court']['reason']='normal report and current court event/role/selection not yet qualified'
    return result


def _pfa1_native_workflow(call,context,generation,*,clock=None,sleep=None):
    """One new initialized case, harmless native proof, then one normally claimed Select request."""
    from mod_test_dispatch import PFA1_NATIVE_REPORT_TEST_ID
    initialized=_pfa1_workflow(call,context,generation,clock=clock,sleep=sleep)
    result={'kind':'PFA1_NATIVE_CANDID_REPORT','initialization':initialized,
        'qualification':{'status':'NOT_OBSERVED'},'local_report':{'status':'NOT_RUN'},
        'court':{'status':'NOT_RUN','role_qualification':'UNKNOWN'}}
    business=initialized['business']
    if business.get('check',{}).get('status')!='PASSED':return result
    original=business['execution'].get('validation',{}).get('after',{}).get('typed_fields',{})
    pending=_read_workflow(call,context,generation,clock=clock,sleep=sleep)
    result['pending']=pending;fields=pending['observation']['typed_fields']
    result['court']['role_qualification']='SAME_ACTOR' if fields.get('pfa1_court_is_actor') is True else 'NOT_SAME_ACTOR'
    if (any(key not in original or fields.get(key)!=original[key] for key in
            ('pfa1_county_id','pfa1_holder_id','pfa1_generation','player_character','root_character'))
            or fields.get('pfa1_native_request')!=original.get('pfa1_execute_request')
            or fields.get('pfa1_native_epoch')!=context['epoch']
            or fields.get('pfa1_native_root_id')!=fields.get('player_character',{}).get('id')
            or fields.get('pfa1_native_generation')!=fields.get('pfa1_generation')
            or fields.get('pfa1_native_nonce')!=fields.get('pfa1_event_nonce')
            or fields.get('pfa1_native_probe') is not True
            or (fields.get('pfa1_native_windows'),fields.get('pfa1_native_seen'),fields.get('pfa1_native_matches'),
                fields.get('pfa1_native_valid'))!=(1,3,1,True)
            or type(fields.get('pfa1_native_option_index')) is not int or not 0<=fields['pfa1_native_option_index']<3
            or fields.get('pfa1_active_count')!=1 or fields.get('pfa1_phase')!=1
            or fields.get('pfa1_reported_present') is not False or fields.get('pfa1_deferred') is not False
            or fields.get('pfa1_native_issued') is not False):
        result['qualification']['reason']='complete unique valid original native model/request proof missing; no Select'
        return result
    result['qualification']['status']='UNIQUE_VALID_NATIVE_OPTION_OBSERVED'
    value=call('mod_script_test_run',test_id=PFA1_NATIVE_REPORT_TEST_ID,arguments={},
        expected_previous_attempt=business['execution']['attempt_id'])
    result['local_report']=value
    execution=value.get('execution') or {};selected=execution.get('selection') or {};bound=execution.get('context') or {}
    if (value.get('status')!='DONE' or execution.get('phase')!='DONE'
            or selected.get('test_id')!=PFA1_NATIVE_REPORT_TEST_ID or selected.get('arguments')!={}
            or selected.get('dispatch_id')!=3 or bound.get('generation')!=generation
            or any((bound.get('binding') or {}).get(key)!=context[key] for key in IDS)):
        raise ValueError('native report request incomplete/foreign/UNKNOWN; no replay')
    if value.get('check',{}).get('status')!='PASSED':return result
    after=execution.get('validation',{}).get('after',{}).get('typed_fields',{})
    result['court']['status']='NOT_OBSERVED_IN_FRESH_REPORT_AFTER'
    if (after.get('pfa1_court_witness_present') is True and after.get('pfa1_court_event')==2
            and after.get('pfa1_court_option') in (1,2,3)
            and after.get('pfa1_court_root_id')==after.get('pfa1_court_id')
            and after.get('pfa1_court_generation')==after.get('pfa1_generation')):
        result['court'].update(status='NORMAL_COURT_OUTCOME_OBSERVED',observation=after)
    return result


def _original_finalize(parent,decision,call,end,retire,endpoint):
    """Normal no-save first; exact-owner recovery never becomes normal-exit proof."""
    result={'close_calls':0,'reconcile_calls':0,'force_calls':0,'finalize_calls':0,'endpoint_complete':False,
        'restoration':'NOT_APPLICABLE','normal_no_save_exit':False,'exit_kind':'NOT_APPLICABLE'}
    try:
        if decision['kind']!='NOT_CALLED':result['restoration']='UNKNOWN'
        if decision['kind'] in ('PROCESS','RECOVERY_ONLY'):
            attempt=decision['binding']['desktop']
            original=decision['launch'];binding=decision['binding'];owner=decision['owner']
            def same(launch):
                if (not isinstance(launch,dict) or any(launch.get(key)!=binding[key] for key in LAUNCH)
                        or any(launch.get(key)!=original.get(key) for key in ('userdata','native_world'))
                        or owner.get('attempt')!=attempt or owner.get('exe')!=binding['exe']
                        or owner.get('user_dir')!=original.get('userdata',{}).get('root')):
                    raise ValueError('original normal-close owner/launch/material identity differs; no recovery')
                return launch
            current=same(original)
            if (decision['kind']=='PROCESS' and not cold_start._terminal(current)
                    and current.get('owned_observation',{}).get('state')=='RELEASED'):
                result['close_calls']=1
                try:closed=call('normal-close','cold_close_request')
                except BaseException as error:
                    result['normal_close_error']=repr(error);closed={}
                result['normal_close']=deepcopy(closed)
                # A refused/unreturned close has no target receipt. Observe once; never repost.
                if not isinstance(closed.get('launch'),dict):
                    closed=call('normal-close-status','cold_status');result['normal_close_status']=deepcopy(closed)
                current=same(closed.get('launch'))
                proof=current.get('native_exit') or {}
                if (not cold_start._terminal(current) and proof.get('v')==2 and proof.get('phase')=='unknown'
                        and proof.get('sent')==['close'] and proof.get('records')==[]
                        and proof.get('request_enqueued') is True and 'reconciliation' not in proof
                        and proof.get('failure',{}).get('kind')=='producer_header'):
                    result['reconcile_calls']=1
                    # The existing API alone admits its classified original claim/deadline/source.
                    reconciled=call('normal-close-reconcile','cold_close_reconcile',expected_attempt=attempt)
                    result['normal_close_reconciliation']=deepcopy(reconciled)
                    current=same(reconciled.get('launch'))
            if not cold_start._terminal(current):
                if (current.get('phase')!='PROCESS_CREATED' or 'force_exit' in current
                        or any(key in current for key in ('error','cleanup_pending','cleanup_errors'))):
                    raise ValueError('original current owner is uncertain or force already claimed; no recovery replay')
                result['force_calls']=1
                forced=call('force','cold_force_terminate',expected_attempt=attempt)
                result['force']=deepcopy(forced);current=same(forced.get('launch'))
                if forced.get('status')!='EXITED' or forced.get('exit_confirmed') is not True:
                    raise ValueError('normal original-owner force lacks an actual terminal receipt')
            if (current.get('phase')!='EXITED' or not cold_start._terminal(current)
                    or current.get('terminal',{}).get('kind')!='verified_process_handle_signaled'):
                raise ValueError('original owner lacks a verified terminal; absence/ACK is not exit')
            result['normal_no_save_exit']=not result['force_calls'] and cold_start.normal_no_save_exit(current)
            result['exit_kind']=('NORMAL_NO_SAVE_EXIT' if result['normal_no_save_exit'] else
                'FORCED_RECOVERY' if result['force_calls'] or 'force_exit' in current else 'EXITED_WITHOUT_NORMAL_PROOF')
            result['finalize_calls']=1
            restored=call('finalize','cold_bootstrap_finalize',expected_attempt=attempt)
            result['finalize']=deepcopy(restored)
            transaction=restored.get('bootstrap') or {}
            if (transaction.get('phase')!='RESTORED' or transaction.get('owner')!=decision['owner']
                    or transaction.get('restoration')!='RESTORED' or transaction.get('read_lease_held') is not False):
                raise ValueError('normal restoration is refused/incomplete/foreign')
            result['restoration']='RESTORED'
        elif decision['kind']=='NO_PROCESS':
            result['finalize_calls']=1
            restored=call('finalize','cold_bootstrap_finalize',expected_attempt=decision['owner']['attempt'])
            transaction=restored.get('bootstrap') or {}
            if (transaction.get('phase')!='RESTORED' or transaction.get('owner')!=decision['owner']
                    or transaction.get('restoration')!='RESTORED' or transaction.get('read_lease_held') is not False):
                raise ValueError('no-process original owner did not restore')
            result['restoration']='RESTORED'
        elif decision['kind']!='NOT_CALLED':raise ValueError('unresolved creation cannot select another recovery owner')
        if decision['kind']!='NOT_CALLED':
            result['endpoint']=endpoint();result['endpoint_complete']=True
    except BaseException as error:result['recovery_error']=repr(error)
    finally:
        try:result['end']=end(result['endpoint_complete'])
        except BaseException as error:result['end_error']=repr(error)
        finally:
            try:result['retirement']=retire()
            except BaseException as error:result['retirement_error']=repr(error)
            if decision['kind']=='NOT_CALLED':
                try:result['endpoint']=endpoint()  # Local proof requires original workers terminal, after retirement.
                except BaseException as error:result['recovery_error']=repr(error)
    return result


def _startup_checkpoint(source,scope,phase,checkpoint):
    """One finite post-boundary observation, never loading or action authority."""
    clock=time.monotonic if phase is None else phase.clock
    value={'authority':False,'status':'UNCOVERED','stage':'AFTER_LOADING_CONTEXT',
        'purpose':contract.LOADING_PURPOSE,'started_monotonic':clock(),'started_utc':utc(),
        'deadline_monotonic':None if phase is None else phase.deadline}
    try:
        decoded=checkpoint.get('last_decoded')
        if (phase is None or scope is None or Path(source)!=Path(phase.source)
                or Path(source)!=Path(scope['source']) or Path(source)!=Path(scope['root'])/'logs/debug.log'
                or scope['profile']!=phase.profile or scope['launch']!=phase.owner):
            raise ValueError('original activation source/phase/context unavailable')
        value.update(source_path=str(source),owner=deepcopy(phase.owner),profile=deepcopy(phase.profile))
        if decoded is None:raise ValueError('no original decoded source anchor; metadata cannot fill it')
        bound=decoded['cursor'];prefix=bytes.fromhex(bound['prefix'])
        if (decoded['public_cursor_written'] is not False or bound['generation']!=decoded['generation']
                or bound['blocked'] or not 0<=bound['offset']<=decoded['finite_eof']
                or len(prefix)>128):
            raise ValueError('last decoded source anchor is incomplete')
        with cold_start._exit_log(bootstrap._plain(Path(source))) as stream:
            held=os.fstat(stream.fileno());before=Path(source).stat();identity=bootstrap._identity(stream)
            generation=observation._generation(before);head=stream.read(128)
            value['source']={'identity':identity,'generation':generation,'finite_eof':held.st_size,
                'held_ctime_ns':held.st_ctime_ns,'path_ctime_ns':before.st_ctime_ns}
            if (identity!=decoded['identity'] or identity!=[before.st_dev,before.st_ino]
                    or generation!=decoded['generation'] or before.st_size<held.st_size
                    or held.st_size<decoded['finite_eof'] or not head.startswith(prefix)):
                raise ValueError('original debug identity/generation/prefix/finite EOF changed')
            stream.seek(max(0,held.st_size-1));tail=stream.read(1) if held.st_size else b''
            stream.seek(0);after_held=os.fstat(stream.fileno());after=Path(source).stat()
            if (bootstrap._identity(stream)!=identity or [after.st_dev,after.st_ino]!=identity
                    or observation._generation(after)!=generation or after_held.st_size<held.st_size
                    or after.st_size<held.st_size or stream.read(len(head))!=head
                    or held.st_size and len(tail)!=1):
                raise ValueError('original debug object unavailable/changed during finite measurement')
        value.update(binding='SAME_DECODED_OBJECT',complete_tail=not held.st_size or tail==b'\n',
            unread_from_decoded_cursor=held.st_size-bound['offset'],
            eof_relation='GROWN_SINCE_DECODED_EOF' if held.st_size>decoded['finite_eof'] else 'SAME_CAPTURED_EOF')
    except BaseException as error:value['error']=repr(error)
    value.update(finished_monotonic=clock(),finished_utc=utc())
    value['within_original_deadline']=(value['deadline_monotonic'] is not None
        and value['finished_monotonic']<value['deadline_monotonic'])
    if value.get('binding')=='SAME_DECODED_OBJECT' and value.get('complete_tail') and value['within_original_deadline']:
        value['status']='COVERED_POINT_ONLY'
    return value


def _loading_error_context(path,expected_identity,binding,guard):
    """One advisory finite error prefix; its bytes never advance the debug progress clock."""
    guard()
    value={'v':1,'purpose':'OWNED_LOADING_ERROR_CONTEXT','authority':False,'public_cursor_written':False,
        'path':str(path),'binding':{key:binding[key] for key in ('run_id','branch_id','epoch')},
        'started_utc':utc(),'started_monotonic':time.monotonic()}
    try:
        path=bootstrap._plain(path)
        if type(expected_identity) is not list or len(expected_identity)!=2 or any(type(v) is not int for v in expected_identity):
            raise ValueError('original prepared error source identity is unavailable')
        with cold_start._exit_log(path) as stream:
            info=os.fstat(stream.fileno());actual=bootstrap._identity(stream)
            if actual!=expected_identity:raise ValueError('original prepared error source object changed')
            end=info.st_size;prefix=stream.read(min(128,end));generation=observation._generation(path.stat())
            value.update(identity=actual,generation=generation,finite_eof=end,captured_finite_eof_utc=utc())
            if end:
                cursor=observation.seed_cursor(binding['run_id'],binding['branch_id'],{'error':path},epoch=binding['epoch'],at_end=False)
                poll=observation.poll_logs(binding['run_id'],binding['branch_id'],{'error':path},cursor,
                    max_records=200,max_bytes_per_source=min(65536,end),transport_capture=False)
                following=poll['next_cursor']['sources']['error'];offset=following['offset']
                if following['generation']!=generation or not 0<=offset<=min(65536,end):
                    raise ValueError('original finite error prefix changed; no reset or skip')
                refused=(poll['gap'] or following['blocked'] or any(row.get('encoding_error') for row in poll['records'])
                    or poll['source_status']['error']['status'] not in ('CURRENT','PARTIAL_LINE'))
                value.update(status='REFUSED' if refused else 'CAPTURED_FINITE_CUT' if offset==end else 'PARTIAL_PREFIX',
                    captured_interval=[0,offset],finite_unread_bytes=end-offset,records=poll['records'],
                    private_cursor=poll['next_cursor'],reader_gap=poll['gap'],source_status=poll['source_status'])
            else:
                value.update(status='CAPTURED_FINITE_CUT',captured_interval=[0,0],finite_unread_bytes=0,
                    records=[],private_cursor=None,reader_gap=False,source_status={'error':{'status':'CURRENT'}})
            after=bootstrap._plain(path).stat();stream.seek(0)
            if (bootstrap._identity(stream)!=actual or [after.st_dev,after.st_ino]!=actual
                    or after.st_size<end or observation._generation(after)!=generation or stream.read(len(prefix))!=prefix):
                raise ValueError('original error source identity/generation/prefix/truncation changed')
    except (OSError,ValueError,cold_start.Error) as error:
        value.update(status='REFUSED',error=repr(error))
    guard()  # Original eligibility failures must propagate, not become advisory success/refusal.
    value.update(finished_utc=utc(),finished_monotonic=time.monotonic())
    return value


class _LoadingProgress:
    """Keep the actual activation tap updated before one milestone callback, even on refusal."""
    def __init__(self,writer,on_bookmark):
        self.writer,self.on_bookmark=writer,on_bookmark
        self.pending=self.started=False
    def write(self,line):
        written=self.writer.write(line)
        self.pending|=json.loads(line).get('bookmark_generation_completed') is True
        return written
    def flush(self):
        self.writer.flush()
        if self.pending and not self.started:
            self.started=True
            self.on_bookmark()


def _execute(profile,root,manifest):
    import cli
    parent,admission,retirement,_=_imports()
    loaded=None;api=None;children={};reader=route=selected=binding=activation=None;decision={'kind':'NOT_CALLED'}
    lifetime=_operation_lifetime.get();execution_active=True
    result={'creation_calls':0,'execution':{'status':'NOT_RUN'},'resources':{'restoration':'NOT_APPLICABLE'},'capture':{'status':'NOT_RUN'},
        'game_hiding':{'status':'UNKNOWN','reasons':['NO_COMPLETE_CONFIGURED_HISTORY']},'run':None}
    run=root/('run-'+manifest['intent']);result['run']=str(run)
    if run.exists():raise cli.Refused('original normal run already exists; no rearm')
    run.mkdir();put(run/'driver-intent.json',{'intent':manifest['intent']})
    def call(label,operation,**parameters):
        if execution_active and lifetime is not None:lifetime.check()
        started=utc()
        if hashfu((cli.PROFILES/(profile+'.json')).read_bytes())!=manifest['profile_sha256']:
            raise cli.Refused('original managed profile bytes changed before normal dispatch')
        try:value=cli.dispatch(operation,profile,**parameters)
        except BaseException as error:
            put(run/(label+'-error-'+uuid.uuid4().hex+'.json'),{'operation':operation,'parameters':parameters,'started_utc':started,'error':repr(error)});raise
        put(run/(label+'-result-'+uuid.uuid4().hex+'.json'),{'operation':operation,'parameters':parameters,'started_utc':started,'returned_utc':utc(),'value':value})
        if execution_active and lifetime is not None:lifetime.check()
        return value
    unused=local=None;custody=retirement.Custody(lambda path,value:put(path,value),readline=lambda:'release\n')
    try:
        if lifetime is not None:lifetime.check()
        api=cold_start.Native()
        unused=parent._UnusedNativeEndpoint(lambda:(api,children,decision,result))
        with cli._profile_lock(profile):loaded=cli._load_profile(profile)
        lease,predecessor=contract.canonical_baseline_gate(api,{'binding':{'profile':cli._fingerprint(loaded)}})
        try:put(run/'canonical-predecessor.json',predecessor)
        finally:lease.__exit__(None,None,None)
        call('observation-init','observe')
        with cli._profile_lock(profile):loaded=cli._load_profile(profile)
        domain=loaded['_domain']
        selected=contract.prepare(run,profile,domain,cli._initial_binding(profile,loaded),surface=True,revision=5,
            recording_policy=contract.ACCEPTED_PREFIX_POLICY,readiness_policy=contract.PREPARATION_READINESS_POLICY,
            cadence_policy=contract.CONTINUOUS_CAPTURE_POLICY,business_policy=contract.BUSINESS_POLICY,
            creation_policy=contract.CREATION_POLICY,control_policy=contract.CONTROL_POLICY,
            business_scope_policy=contract.CAPTURE_CONTINUITY_POLICY,game_hiding_policy=POLICY)
        desktop=api.input_desktop_name()
        local=parent._NoGameResources(lambda:(api,children,decision,result,binding,spawn),run)
        deadline=time.monotonic()+10;put(run/'plan.json',{'mode':'NORMAL_OWNED_READ','desktop':desktop,'deadline':None,'startup_deadline_monotonic':deadline})
        children['helper']=local.spawn(api,run,'helper',desktop)
        while not (run/'surface-helper.json').exists():
            if time.monotonic()>=deadline or not api.running(children['helper'][0]):raise RuntimeError('original helper startup boundary')
            time.sleep(.01)
        children['observer']=local.spawn(api,run,'observer',desktop)
        channel={key:children['observer'][1][key] for key in contract.IDENTITY};put(run/'observer-channel.json',channel)
        reader=contract.Reader(run,channel,selected)
        view=parent.wait_readiness(reader,api,children['observer'][0],deadline)
        start=contract.request_boundary(run,'start',view);ack=parent.wait_start_ack(reader,start,api,children['observer'][0])
        put(run/'qualified-start.json',ack)
        predecessor=ack['baseline_predecessor']
        if predecessor is not None and (type(predecessor) is not dict
                or type(predecessor.get('desktop')) is not str or not predecessor['desktop']):
            raise ValueError('qualified predecessor must be null or name its original desktop')
        previous=None if predecessor is None else predecessor['desktop'];result['creation_calls']=1
        created=call('create','cold_next_attempt' if previous else 'cold_start',**({'expected_previous_attempt':previous,'observation_run':str(run)} if previous else {'observation_run':str(run)}))
        decision=creation_outcome(created,selected);binding=decision.get('binding')
        put(run/'creation-outcome.json',decision)
        if decision['kind']!='PROCESS':raise RuntimeError('normal creation did not yield exact released owner: '+decision['kind'])
        startup=startup_functions()
        route=admission.Admission(run,role='preparation',purpose=contract.BUSINESS_PURPOSE)
        route.operation_lifetime=lifetime
        checkpoint={'authority':False,'purpose':contract.LOADING_PURPOSE};result['startup_checkpoint']=checkpoint
        phase=scope=None
        def loading_health():
            current=route.activation_phase;clock=time.monotonic if current is None else current.clock
            def guard_time():
                try:return clock()
                except BaseException:return None
            item={'entered_monotonic':guard_time(),'deadline_monotonic':None if current is None else current.deadline,
                'purpose':contract.LOADING_PURPOSE,'outcome':'ENTERED'};checkpoint['loading_guard']=item
            try:
                value=route.observe_loading();item['outcome']='RETURNED';return value
            except BaseException as error:
                item.update(outcome='REFUSED',error=repr(error),reader_wait_ready=getattr(error,'reader_wait_ready',None))
                raise
            finally:
                item['returned_monotonic']=guard_time()
                item['timing_covered']=item['entered_monotonic'] is not None and item['returned_monotonic'] is not None
        try:
            with (run/'loading-progress.jsonl').open('x',encoding='utf-8') as progress:
                with parent.activation_phase(startup,route,profile,binding) as phase,fixed_preparation(startup,route).live_preparation(
                        profile,binding,loading_health,lambda:(run/'controller-stop.json').exists()) as (scope,guard):
                    def capture_loading_error():
                        origin={'profile':profile,'owner':deepcopy(binding),'domain':domain.record['id']}
                        value={'authority':False,'status':'ENTERED','purpose':'OWNED_LOADING_ERROR_CONTEXT','origin':origin}
                        checkpoint['error_context']=value
                        path=loaded['_sources'].get('error');original=domain.record['files'].get('logs/error.log')
                        if path!=domain.root/'logs/error.log' or not isinstance(original,dict):
                            value.update(status='REFUSED',error='no exact original configured/prepared error source; no substitute')
                        else:
                            try:value={**_loading_error_context(path,original.get('identity'),scope['profile'],guard),'origin':origin}
                            except BaseException as error:
                                value.update(status='UNCOVERED',error=repr(error));raise
                            checkpoint['error_context']=value
                        put(run/'loading-error-context.json',value)
                    tap=_LoadingProgress(progress,capture_loading_error)
                    activation,_=parent.capture_activation(startup,route,Path(scope['source']),scope,tap,guard,checkpoint=checkpoint)
                    guard.admit();put(run/'startup-activation.json',activation)
        finally:
            error=sys.exception()
            if error is not None:checkpoint['original_error']=repr(error)
            try:checkpoint['debug_snapshot']=_startup_checkpoint(None if phase is None else phase.source,scope,phase,checkpoint)
            except BaseException as diagnostic_error:
                checkpoint['debug_snapshot']={'authority':False,'status':'UNCOVERED','error':repr(diagnostic_error)}
        bound=call('bind','cold_session_bind',expected_attempt=binding['desktop'])
        if bound.get('status') not in ('BOUND','ALREADY_BOUND'):raise ValueError('normal original bind refused')
        with startup.bound_owner(profile) as (scope,state,source):startup.check_bound(activation,scope,state,source)
        context={**{key:loaded[key] for key in IDS},'launch':binding};generation=state['cursor']['sources']['debug']['generation']
        def technical_call(operation,**parameters):return route.call(startup,profile,context,operation,lambda op,**kw:call('technical',op,**kw),**parameters)
        parent.capture_technical(SimpleNamespace(prepare_technical=prepare_technical),route,profile,context,generation,
            technical_call,route.observe,lambda label,value:put(run/(label+'.json'),value))
        def public(operation,**parameters):return _public_workflow_call(route,startup,profile,context,
            lambda op,**kw:call('business',op,**kw),operation,**parameters)
        workflow={'read_only':_read_workflow,PFA1_WORKFLOW:_pfa1_workflow,PFA1_MODEL_WORKFLOW:_pfa1_model_workflow,
            PFA1_NATIVE_WORKFLOW:_pfa1_native_workflow}[manifest['workflow']]
        result['execution']={'status':'QUALIFICATION_ONLY' if manifest['workflow']==PFA1_MODEL_WORKFLOW else 'COMPLETE',
            'result':workflow(public,context,generation)}
    except BaseException as error:
        result['execution'].update(status='UNKNOWN' if result.get('creation_calls') else 'REFUSED',error=repr(error),traceback=traceback.format_exc())
    finally:
        execution_active=False
        if route is not None:route.operation_lifetime=None
        if api is not None:
            if result.get('creation_calls') and decision['kind'] in ('NOT_CALLED','UNRESOLVED') and selected is not None:
                try:decision=recover_creation(decision,selected,lambda label,operation:call(label,operation));binding=decision.get('binding')
                except BaseException as error:decision={'kind':'UNRESOLVED','error':repr(error)}
            def endpoint():
                if decision['kind'] in ('PROCESS','RECOVERY_ONLY'):return parent.completed_endpoint(profile,decision,binding)
                if result.get('creation_calls'):raise ValueError('no successful ownerless endpoint')
                if local is not None:return local()
                if unused is not None:return unused()
                raise ValueError('original local Native ownership was not established')
            if decision['kind'] in ('PROCESS','RECOVERY_ONLY'):
                endpoint.resource_retirement=lambda:parent.resource_retirement_evidence(profile,decision,binding)
                endpoint.capture_recovery=lambda:parent.begin_capture_recovery(run,parent.closing_reader(run,reader,route),decision)
            elif decision['kind']=='NO_PROCESS' and local is not None and selected is not None:
                endpoint.resource_retirement=local.no_process(profile,decision,selected,custody)
            elif not result.get('creation_calls') and local is not None:
                endpoint.local_resources=local
            def end(complete):return parent.end_capture(run,parent.closing_reader(run,reader,route),complete,
                lambda:None if api.running(children['observer'][0]) else (_ for _ in ()).throw(RuntimeError('original observer terminal before cut')))
            def retire():
                if decision['kind']=='NOT_CALLED' and local is not None:
                    try:local._state()
                    except BaseException as error:custody.deferred='unresolved original NoGame worker provenance: '+repr(error)
                return custody.retire(run,api,children.get('observer',(None,))[0],children.get('helper',(None,))[0],time.monotonic()+10)
            endpoint.capture_end=end
            finish=lambda *args:_original_finalize(parent,*args)
            settlement=custody.finish(lambda *args:parent.finish_capture(finish,*args),decision,call,end,retire,endpoint)
            result['resources']={key:deepcopy(value) for key,value in settlement.items() if key not in ('end','endpoint')}
            result['capture']=settlement.get('end') or {'status':'INCOMPLETE'}
            roles=settlement.get('retirement',{}).get('roles',{})
            all_terminal=set(roles)==set(children) and all(value.get('terminal') is True for value in roles.values())
            try:
                result['resources']['cleanup_errors']=custody.release();result['resources']['retained_handles']=len(api.owned)
                result['resources']['retirement']=deepcopy(custody.retirement_result)
                if decision['kind'] in ('NOT_CALLED','NO_PROCESS'):
                    result['resources']['resource_retirement_safe']=custody.resource_retirement_safe
                    result['resources']['local_resource_proof' if decision['kind']=='NOT_CALLED' else 'no_process_resource_proof']=deepcopy(custody.endpoint_revalidation)
            except BaseException as error:
                global _retained_custody
                _retained_custody=(profile,custody)
                result['resources'].update(retained_handles=len(api.owned),custody='ORIGINAL_OBJECTS_RETAINED',release_error=repr(error))
            if selected and reader and binding:
                try:
                    active=parent.closing_reader(run,reader,route);prefix=result['capture'].get('prefix') or {}
                    result['game_hiding']=contract.configured_game_hiding(selected,prefix,decision.get('launch') or {},
                        coverage=active.configured_coverage(prefix,decision.get('launch') or {},activation=activation,
                            settlement=settlement,resources=result['resources']))
                except BaseException as error:
                    result['game_hiding']={'status':'UNKNOWN','reasons':['CONFIGURED_CAPTURE_PROJECTION_INCOMPLETE'],'error':repr(error)}
        result['finished_utc']=utc()
    return result


_retained_custody=None  # The original failed call only; no queue, new owner or resumable business work.


def historical(profile):
    import cli
    path=_runtime_root(profile)/'operation.json'
    if not path.exists():return {'status':'NOT_STARTED','profile':profile,'current_world':'NOT_CHECKED','mutation_replayed':False}
    value=read(path)
    return {'status':'UNKNOWN' if value.get('phase')!='FINISHED' else 'HISTORICAL_RESULT','current_world':'NOT_CHECKED',
        'mutation_replayed':False,'operation':value,'runtime_verified':False,'in_process_execution':_active_profile==profile}


def factory(profile,*,mode,workflow='read_only'):
    """The same pinned normal factory for library, CLI and stdio; no historical field template."""
    import cli
    root,manifest=prepared_runtime(profile,mode=mode,workflow=workflow)
    loaded=cli._load_profile(profile)
    domain=loaded.get('_domain')
    if domain is None:raise cli.Refused('UNSUPPORTED_RENDER_MATERIAL: prepare new owned windowed material before managed execution')
    try:
        domain.verify()
        contract.checked_windowed_material(domain.record.get('rendering_contract'),domain.entry_spec)
        with domain.rendering_input_lease():pass
    except (ValueError,KeyError) as error:raise cli.Refused(str(error)) from error
    manifest={**manifest,'intent':cli._entry_spec(loaded)['intent']}
    execute=_execute_v2 if manifest.get('runtime_version')==CANONICAL_RUNTIME_VERSION else _execute
    return SimpleNamespace(root=root,spec=manifest,execute=lambda:execute(profile,root,manifest))


def _fresh_history(profile):
    """Admit an idle settled slot without discarding history or reducing request IDs."""
    import cli
    from transport import _slot_lock,PULSE
    loaded=cli._load_profile(profile)
    bus=cli._transport(profile,loaded)
    if cli._state_path(profile).exists():
        retained=cli._load_state(profile,loaded,allow_rebind=True)
        cli._refuse_active_workflow(profile,loaded,retained,transport=bus)
        if (retained.get('transport_backlog') or any(not isinstance(batch,dict) or batch.get('count') != 0
                for batch in retained.get('transport_batches', []))):
            raise cli.Refused('captured action evidence still needs its original reconciliation before launch')
    with _slot_lock(bus.slot_path):
        state=bus._load(locked=True)
        if (state.get('pending') is not None or bus.slot.get('owner') is not None
                or state.get('requires_rebind') or state.get('sealed_unknown')
                or read(bus.journal_path)!=state or bus.request_path.read_bytes()!=PULSE.encode('utf-8')):
            raise cli.Refused('original slot has pending/UNKNOWN/rebind or changed idle bytes; preserve it')


def run(profile,*,mode,workflow='read_only',deadline_monotonic=None,persistent=False):
    import cli
    global _active_profile
    if mode!='silent_managed' or workflow not in WORKFLOWS:raise cli.Refused('explicit silent_managed and a supported fixed workflow required')
    if persistent and workflow!='read_only':raise cli.Refused('persistent open has no automatic business workflow')
    held=False;token=None;history_pristine=False;admission_write_attempted=False;pre_admission_error=None
    try:
        with cli._profile_lock(profile):
            root=_runtime_root(profile)
            existing=(root/'operation.json').exists()
            if existing and not persistent:return historical(profile)
            if not existing:
                if _retained_custody is not None:raise cli.Refused('original managed resource custody is still retained')
                if not _operation_lock.acquire(blocking=False):raise cli.Refused('original managed operation is active; no second owner')
                held=True;_active_profile=profile
                normal=factory(profile,mode=mode,workflow=workflow);root,manifest=normal.root,normal.spec
                _fresh_history(profile);history_pristine=True
                lifetime=InvocationLifetime(profile,deadline_monotonic);lifetime.check()
                token=_operation_lifetime.set(lifetime)
                record={'v':1,'profile':profile,'phase':'ADMITTED','spec':manifest,'admitted_utc':utc(),
                        'lifetime':lifetime.receipt()}
                if persistent:record['persistent']=True
                admission_write_attempted=True
                put(root/'operation.json',record)
        if existing:return persistent_status(profile)
        # No actor/request/Mod-run entry context is installed during bootstrap.
        execution_invoked = False
        monitor_attachment_error = None
        try:
            if persistent:
                try:
                    record = _attach_monitor(profile, record)
                except Exception as diagnostic:
                    # Optional collection cannot veto an admitted independent launch.
                    # Recover a diagnostic id committed before a lost start return,
                    # while the original non-diagnostic admission stays authoritative.
                    with cli._profile_lock(profile):
                        attached = read(root/'operation.json')
                        if (attached.get('phase') != 'ADMITTED' or attached.get('spec') != manifest
                                or {k:v for k,v in attached.items() if k!='monitor'} !=
                                    {k:v for k,v in record.items() if k!='monitor'}):
                            raise cli.Refused('original launch admission changed during monitor attachment')
                        record = attached
                    monitor_attachment_error = repr(diagnostic)
            execution_invoked = True
            value=(_execute_v2(profile,root,manifest,keep_open=True) if persistent else normal.execute())
            if monitor_attachment_error is not None:
                value['monitoring'] = {'status': 'UNAVAILABLE', 'error': monitor_attachment_error,
                                       'launch_blocked': False}
        except BaseException as error:
            value={'execution':{'status':'UNKNOWN' if execution_invoked else 'REFUSED','error':repr(error),
                               'game_execution_invoked':execution_invoked},
                'resources':{'restoration':'UNKNOWN' if execution_invoked else 'NOT_STARTED',
                             'resources_released':not execution_invoked,'cleanup_errors':[]},
                'capture':{'status':'UNKNOWN'},'game_hiding':{'status':'UNKNOWN'}}
            if persistent:
                with cli._profile_lock(profile):
                    attached = read(root/'operation.json')
                    if (attached.get('phase') == 'ADMITTED' and attached.get('spec') == manifest
                            and {k:v for k,v in attached.items() if k!='monitor'} ==
                                {k:v for k,v in record.items() if k!='monitor'}):
                        record = attached  # A durable diagnostic id survived a lost automatic-start return.
        if persistent:
            with cli._profile_lock(profile):
                opened_record = read(root/'operation.json')
                remains_open = opened_record.get('phase') == 'OPEN' and opened_record.get('spec') == manifest
            if not remains_open:
                _finish_monitor(profile, record, value.setdefault('resources', {}))
        with cli._profile_lock(profile):
            current=read(root/'operation.json')
            if persistent and current.get('phase')=='OPEN' and current.get('spec')==manifest:
                record=current  # The durable handoff already committed; never close it on a lost return.
            else:
                if current!=record:raise cli.Refused('original managed admission record changed; outcome retained without overwrite')
                record.update(phase='FINISHED',result=value,finished_utc=utc(),lifetime=lifetime.receipt())
                cli._atomic_json(root/'operation.json',record)
        if persistent:return persistent_status(profile)
        return {'status':'OWNED_SESSION_RESULT','operation':record,'current_world':'HISTORICAL_AT_RETURN','mutation_replayed':False,
            'runtime_complete':(_v2_complete(value) if manifest.get('runtime_version')==CANONICAL_RUNTIME_VERSION else
                value.get('execution',{}).get('status')=='COMPLETE'
                and value.get('resources',{}).get('restoration')=='RESTORED'
                and value.get('resources',{}).get('normal_no_save_exit') is True
                and value.get('capture',{}).get('status')=='COMPLETE_HISTORICAL_CLOSING'
                and value.get('game_hiding',{}).get('status')=='PASS')}
    except cli.Refused as error:
        if history_pristine and not admission_write_attempted:pre_admission_error=error
        raise
    finally:
        if token is not None:_operation_lifetime.reset(token)
        if held:
            _active_profile=None
            if pre_admission_error is not None:
                pre_admission_error.owned_no_admission={'v':1,'kind':'OWNED_RUN_NOT_ADMITTED','profile':profile,
                    'deadline_monotonic':deadline_monotonic,'settled_history_checked':True,
                    'admission_write_attempted':False,'execution_invoked':False}
            _operation_lock.release()


def settle(profile):
    """Only normal release of already-retained original handles; never repeat stop/force/finalize."""
    import cli
    global _retained_custody
    if not _operation_lock.acquire(blocking=False):
        selected,active=_retained_custody,_active_profile
        pending={}
        if selected is not None and selected[0]==profile and active in (None,profile):
            try:
                path=_runtime_root(profile)/'operation.json';original=read(path)
                if (original.get('phase')=='FINISHED' and _retained_custody is selected
                        and _active_profile==active):
                    pending={'resources_pending':True,'pending_operation':original}
            except (OSError,ValueError):pass  # No release was attempted; unreadable correlation is not retry authority.
        return {'status':'ORIGINAL_OPERATION_ACTIVE' if active==profile else 'CUSTODY_RETAINED',**pending,
            'error':'original managed operation or custody release is active','mutation_replayed':False}
    try:
        with cli._profile_lock(profile):
            operation=_runtime_root(profile)/'operation.json'
            original=read(operation) if operation.exists() else None
            if original is not None and original.get('phase')!='FINISHED':
                return {'status':'ORIGINAL_OPERATION_ACTIVE' if _active_profile==profile else 'ORIGINAL_OPERATION_UNRESOLVED',
                    'result':historical(profile),'mutation_replayed':False}
            if _retained_custody is None:return {'status':'NO_IN_PROCESS_CUSTODY','result':historical(profile),'mutation_replayed':False}
            selected=_retained_custody;name,custody=selected
            if name!=profile:raise cli.Refused('original managed custody belongs to another profile')
            if original is None:raise cli.Refused('original managed operation record is missing; custody retained')
        try:
            # The original endpoint validator takes its own profile/owner locks.
            released=custody.release()
            if released:raise cli.Refused('original disposer reported cleanup errors; custody retained')
            with cli._profile_lock(profile):
                if _retained_custody is not selected or read(operation)!=original:
                    raise cli.Refused('original custody or operation changed during release; preserve it')
                value={**original,'resource_release':{'at_utc':utc(),'cleanup_errors':released}}
                cli._atomic_json(operation,value)
                _retained_custody=None
        except BaseException as error:return {'status':'CUSTODY_RETAINED','error':repr(error),
            'resources_pending':getattr(custody,'pending',False) or isinstance(error,OSError) and getattr(custody,'disposed',False),
            'mutation_replayed':False}
        return {'status':'ORIGINAL_RESOURCES_RELEASED','cleanup_errors':released,'mutation_replayed':False,'business_replayed':False}
    finally:_operation_lock.release()


def _spec_v2(profile,mode,workflow):
    import cli
    if mode!='silent_managed' or workflow not in WORKFLOWS:
        raise cli.Refused('explicit silent_managed and a supported workflow required')
    loaded=cli._load_profile(profile);cold=loaded.get('cold_start') or {}
    if cold.get('owned_userdata') is not True or not isinstance(cold.get('native_world'), dict):
        raise cli.Refused('canonical managed launch requires the supported owned native-world preset')
    bootstrap.validate_native_world(cold['native_world'])
    # The business catalog is not the authority for a read-only lifecycle.
    if workflow!='read_only':
        _spec(profile,mode,workflow)
    raw=(cli.PROFILES/(profile+'.json')).read_bytes()
    return loaded,{'v':1,'profile':profile,'profile_sha256':hashfu(raw),'mode':mode,
        'workflow':workflow,'game_hiding_policy':CANONICAL_POLICY}


def _v2_modules(*,native_state=False,native_outcome=False,native_application=False):
    # Only canonical modules used by the public lifecycle and selected workflows.
    names=('cli','server','bootstrap','cold_start','child_environment','owned_process_group','owned_observation','observation','transport','actions',
        'mod_test_dispatch','mod_test_catalog','mod_test_assertions','state_views','snapshots',
        'lifecycle','bridge','runtime_material','runtime_debug','runtime_event','runtime_native_event','runtime_stock_event',
        'runtime_checkpoint','runtime_monitor','monitor_host','monitor_state','monitor_profile','workflow_history',
        'yu_succession','clock_and_saves')
    if native_state or native_outcome or native_application:names+=('native_exit_state','native_exit_host')
    if native_outcome:names+=('native_exit_outcome',)
    if native_application:names+=('native_exit_application',)
    return (sys.modules[__name__],)+tuple(__import__(name) for name in names)


def _v2_sources(*,native_state=False,native_outcome=False,native_application=False):
    modules=_v2_modules(native_state=native_state,native_outcome=native_outcome,native_application=native_application)
    return {str(Path(module.__file__).resolve()):hashfu(Path(module.__file__).read_bytes()) for module in modules}


def _v2_functions(*,native_state=False,native_outcome=False,native_application=False):
    """Fresh-source identity for canonical executing functions; never execute Source."""
    value={}
    def codes(code):
        yield code
        for child in code.co_consts:
            if isinstance(child,types.CodeType):yield from codes(child)
    for module in _v2_modules(native_state=native_state,native_outcome=native_outcome,native_application=native_application):
        path=Path(module.__file__).resolve();raw=path.read_bytes()
        compiled={code.co_qualname:code for code in codes(compile(raw,module.__file__,'exec',dont_inherit=True))}
        tree=ast.parse(raw)
        for node in tree.body:
            if not isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):continue
            names=[(node.name,getattr(module,node.name,None))]
            if isinstance(node,ast.ClassDef):
                cls=getattr(module,node.name,None)
                names=[(node.name+'.'+part.name,getattr(cls,part.name,None)) for part in node.body
                    if isinstance(part,(ast.FunctionDef,ast.AsyncFunctionDef))]
            for name,fn in names:
                if isinstance(fn,property):fn=fn.fget
                if isinstance(fn,(staticmethod,classmethod)):fn=fn.__func__
                if inspect.ismethod(fn):fn=fn.__func__
                fn=inspect.unwrap(fn)
                if not inspect.isfunction(fn) or Path(fn.__code__.co_filename).resolve()!=path:
                    raise ValueError('canonical executing function is substituted: '+module.__name__+'.'+name)
                expected=compiled.get(fn.__code__.co_qualname)
                actual=hashfu(marshal.dumps(fn.__code__,2))
                if expected is None or actual!=hashfu(marshal.dumps(expected,2)):
                    raise ValueError('canonical executing function differs from Source: '+name)
                value[module.__name__+'.'+name]=actual
    return value


def _v2_exit_sources(version):
    contract = {
        3: ('native_state', 'native-state-exit-v3'),
        4: ('native_outcome', 'native-no-save-outcome-v4'),
        5: ('native_application', bootstrap.APPLICATION_EXIT_CARRIER),
        6: ('native_application', bootstrap.APPLICATION_EXIT_COMMIT_CARRIER),
    }.get(version)
    if contract is None:
        return {}, []
    flag, extension = contract
    return {flag: True}, [extension]


def prepare_runtime(profile,*,mode,workflow='read_only'):
    """Prepare a new canonical lifecycle; never replace legacy preparations/history."""
    import cli
    with cli._profile_lock(profile):
        loaded,spec=_spec_v2(profile,mode,workflow);root=_runtime_root(profile)
        if root.exists():raise cli.Refused('prepared runtime already exists; preserve it, no replacement')
        cold = loaded['cold_start']
        core = bootstrap.is_runtime_world(cold['native_world'])
        exit_carrier = None
        if loaded.get('_domain') is not None:
            exit_version = loaded['_domain'].record.get('native_exit', {}).get('version')
        elif core:
            exit_carrier = 'state-outcome-v4'
            if cold['native_world']['game_version'] == '1.20.1.2':
                with Path(cold['exe']).open('rb') as engine:
                    if hashlib.file_digest(engine, 'sha256').hexdigest() == bootstrap.APPLICATION_EXIT_EXE_SHA256:
                        exit_carrier = bootstrap.APPLICATION_EXIT_COMMIT_CARRIER
            exit_version = bootstrap.CORE_EXIT_CARRIERS[exit_carrier]
        else:
            exit_version = 2
        options, extensions = _v2_exit_sources(exit_version)
        sources, functions = _v2_sources(**options), _v2_functions(**options)
        prepared=cli._prepare_owned_domain(profile,loaded,rendering_selection=
            bootstrap.WINDOWED_DX11_SELECTIONS[loaded['cold_start']['native_world']['game_version']],
            business_catalog_required=workflow!='read_only',
            material_selection='runtime_core' if core else None, exit_carrier=exit_carrier)
        loaded=cli._load_profile(profile);domain=loaded['_domain'];domain.verify()
        manifest={**spec,'runtime_version':CANONICAL_RUNTIME_VERSION,'sources':sources,'functions':functions,
            'source_extensions': extensions,
            'prepared_at_utc':utc(),'rendering':deepcopy(prepared['userdata']['rendering_contract']),
            'domain':{'id':domain.record['id'],'root':str(domain.root),
                'root_identity':domain.record['directories']['']},'programs':{},
            'capture_policy':'NOT_REQUESTED','launch_contract':CANONICAL_POLICY}
        if _v2_sources(**options) != sources or _v2_functions(**options) != functions:
            raise cli.Refused('canonical Source changed during preparation')
        root.mkdir(parents=True,exist_ok=False);put(root/'manifest.json',manifest)
        return {'operation':'owned_session_prepare','status':'SOURCE_PREPARED','profile':profile,
            'runtime':str(root),'manifest':manifest,'Native':'NOT_CONSTRUCTED','runtime_verified':False}


def _prepared_runtime_v2(profile,*,mode,workflow,root,manifest):
    import cli
    loaded,spec=_spec_v2(profile,mode,workflow)
    domain = loaded.get('_domain')
    options, extensions = _v2_exit_sources(domain.record.get('native_exit', {}).get('version') if domain else None)
    if (any(manifest.get(key)!=value for key,value in spec.items())
            or manifest.get('launch_contract')!=CANONICAL_POLICY or manifest.get('programs')!={}
            or manifest.get('capture_policy')!='NOT_REQUESTED'
            or manifest.get('source_extensions',[]) != extensions
            or manifest.get('sources') != _v2_sources(**options)
            or manifest.get('functions') != _v2_functions(**options)):
        raise cli.Refused('original canonical preparation/source changed; no execution')
    if domain is None:raise cli.Refused('canonical owned domain is missing')
    domain.verify()
    if (manifest.get('domain')!={'id':domain.record['id'],'root':str(domain.root),'root_identity':domain.record['directories']['']}
            or manifest.get('rendering')!=domain.record.get('rendering_contract')):
        raise cli.Refused('canonical prepared material or rendering changed')
    with domain.rendering_input_lease():pass
    return root,manifest


def _wait_startup_v2(profile,loaded,launch,call,check,progress,*,sleep=time.sleep):
    """Bounded actual source readiness before publishing the first game request."""
    source=loaded['_sources']['debug'];cursor=None;player={}
    while True:
        check()
        current=call('startup-status','cold_process_status')
        if (current.get('status')!='RUNNING' or current.get('non_input_at_sample') is not True
                or current.get('cleanup_errors')
                or any(current.get('launch',{}).get(key)!=launch.get(key) for key in LAUNCH)):
            raise ValueError('original managed child is not RUNNING/non-input during startup')
        if source.is_file() and source.stat().st_size:
            if source.stat().st_mtime_ns<(launch['created_filetime']-116444736000000000)*100:
                raise ValueError('startup log predates the original managed creation')
            cursor,ready=drain_startup(source,cursor,loaded,progress,startup_marker=True,startup_state=player)
            if ready:return cursor
        sleep(.1)


def _finalize_v2(decision,call):
    """Original owner only: close once, allowed exact recovery, then restore."""
    result={'restoration':'NOT_APPLICABLE','normal_no_save_exit':False,'exit_kind':'NOT_APPLICABLE',
        'close_calls':0,'force_calls':0,'finalize_calls':0,'cleanup_errors':[],'resources_released':False}
    try:
        kind=decision['kind']
        if kind=='NOT_CALLED':
            result['resources_released']=True;return result
        result['restoration']='UNKNOWN'
        if kind=='UNRESOLVED':raise ValueError('unresolved creation; preserve its original owner')
        owner=decision['owner'];attempt=owner['attempt'];original=decision['launch']
        def same(launch):
            if (not isinstance(launch,dict) or launch.get('desktop')!=attempt
                    or any(launch.get(key)!=original.get(key) for key in (*LAUNCH,'userdata','native_world','bootstrap_owner'))):
                raise ValueError('managed recovery does not bind the original owner')
            return launch
        current=original
        if kind in ('PROCESS','RECOVERY_ONLY'):
            current=same(call('close-status','cold_status').get('launch'))
            if not cold_start._terminal(current):
                if 'force_exit' in current:
                    raise ValueError('original force recovery already claimed; observe it, never post another effect')
                if current.get('managed_launch',{}).get('state')=='RELEASED' and 'native_exit' not in current:
                    result['close_calls']=1
                    try:result['normal_close']=call('normal-close','cold_close_request')
                    except BaseException as error:result['normal_close_error']=repr(error)
                    current=same(call('close-readback','cold_status').get('launch'))
                if not cold_start._terminal(current):
                    if ('force_exit' in current or current.get('phase')!='PROCESS_CREATED'
                            or any(key in current for key in ('error','cleanup_pending','cleanup_errors'))):
                        raise ValueError('original recovery is already claimed or uncertain; no replay')
                    result['force_calls']=1
                    result['force']=call('force','cold_force_terminate',expected_attempt=attempt)
                    current=same(result['force'].get('launch'))
            if current.get('phase')!='EXITED' or not cold_start._terminal(current):
                raise ValueError('original managed owner has no verified terminal')
            result['normal_no_save_exit']=cold_start.normal_no_save_exit(current)
            result['exit_kind']=('NORMAL_NO_SAVE_EXIT' if result['normal_no_save_exit'] else
                'FORCED_RECOVERY' if 'force_exit' in current else 'EXITED_WITHOUT_NORMAL_PROOF')
        elif kind!='NO_PROCESS':raise ValueError('unknown managed creation classification')
        result['finalize_calls']=1
        result['finalize']=call('finalize','cold_bootstrap_finalize',expected_attempt=attempt)
        boot=result['finalize'].get('bootstrap') or {}
        if (boot.get('owner')!=owner or boot.get('phase')!='RESTORED'
                or boot.get('restoration')!='RESTORED' or boot.get('read_lease_held') is not False):
            raise ValueError('original managed restoration is incomplete or foreign')
        if original.get('owned_process_group') is not None or original.get('process_group_required') == 1:
            group=result['finalize'].get('owned_process_group') or {}
            if group.get('phase')!='EMPTY' and not (kind=='NO_PROCESS' and group.get('phase')=='NOT_CREATED'):
                raise ValueError('original managed descendants have no verified empty terminal')
            result['owned_process_group']=deepcopy(group)
        result['restoration']='RESTORED';result['resources_released']=True
    except BaseException as error:
        result['recovery_error']=repr(error)
    return result


def _predecessor_v2(loaded):
    """Read retained executable history solely to select the exact next token.

    A new owned userdata profile cannot use the previous owner's live status
    entry. The selected cold_next_attempt still validates that owner's terminal
    and restored bootstrap before any new creation.
    """
    import cli
    exe=cold_start.executable(loaded['cold_start']['exe'])
    path=cold_start.record_path(cli.SESSIONS,exe)
    with cli._profile_lock(path.stem):
        _,launch=cold_start._latest(path,exe)
        return deepcopy(launch)


def _execute_v2(profile,root,manifest,*,keep_open=False):
    import cli
    lifetime=_operation_lifetime.get()
    if lifetime is None:raise cli.Refused('canonical execution requires the original invocation lifetime')
    result={'creation_calls':0,'execution':{'status':'NOT_RUN'},'capture':{'status':'NOT_REQUESTED'},
        'game_hiding':{'policy':CANONICAL_POLICY,'capture_coverage':'NOT_REQUESTED','status':'NOT_CHECKED'}}
    run=root/('run-'+manifest['intent']);run.mkdir(exist_ok=False);result['run']=str(run)
    decision={'kind':'NOT_CALLED'};executing=True;handoff_attempted=False
    def call(label,operation,**parameters):
        if executing:lifetime.check()
        if hashfu((cli.PROFILES/(profile+'.json')).read_bytes())!=manifest['profile_sha256']:
            raise cli.Refused('original managed profile bytes changed')
        value=cli.dispatch(operation,profile,**parameters)
        put(run/(label+'-'+uuid.uuid4().hex+'.json'),{'operation':operation,'value':value,'returned_utc':utc()})
        if executing:lifetime.check()
        return value
    with cli._profile_lock(profile):loaded=cli._load_profile(profile)
    domain=loaded['_domain'];selected={'root':str(domain.root),'root_identity':domain.record['directories'][''],
        'domain':domain.record['id'],'entry':domain.entry_spec,'binding':cli._initial_binding(profile,loaded)}
    try:
        call('observation-init','observe')
        lifetime.check()
        previous_launch=_predecessor_v2(loaded)
        put(run/'predecessor.json',{'launch':previous_launch,'current_world':'HISTORICAL_NOT_SAMPLED',
            'purpose':'EXACT_NEXT_ATTEMPT_SELECTION_ONLY','returned_utc':utc()})
        lifetime.check()
        operation='cold_next_attempt' if previous_launch else 'cold_start'
        arguments={'expected_previous_attempt':previous_launch['desktop']} if previous_launch else {}
        lifetime.check();result['creation_calls']=1;decision={'kind':'UNRESOLVED'}
        with cold_start.canonical_launch(lifetime.deadline,lifetime.check):
            created=call('create',operation,**arguments)
        decision=creation_outcome(created,selected)
        launch=created.get('launch') or {}
        if decision['kind']=='RECOVERY_ONLY' and launch.get('managed_launch',{}).get('state')=='RELEASED':
            decision['kind']='PROCESS'
        put(run/'creation-outcome.json',decision)
        if decision['kind']!='PROCESS':raise ValueError('managed creation did not yield a released exact owner')
        result['game_hiding'].update(status='PRIVATE_DESKTOP_AT_CREATION',launch=deepcopy(launch.get('managed_launch')))
        with (run/'startup-progress.jsonl').open('x',encoding='utf-8') as progress:
            _wait_startup_v2(profile,loaded,launch,call,lifetime.check,progress)
        bound=call('bind','cold_session_bind',expected_attempt=launch['desktop'])
        if bound.get('status') not in ('BOUND','ALREADY_BOUND'):raise ValueError('original managed bind refused')
        with cli._profile_lock(profile):state=cli._load_state(profile,cli._load_profile(profile))
        context={**{key:loaded[key] for key in IDS},'launch':{key:launch[key] for key in LAUNCH}}
        generation=state['cursor']['sources']['debug']['generation']
        if keep_open:
            # A session outlives this opening call, never its original finite invocation authority.
            result['execution']={'status':'OPEN','binding':context,'source_generation':generation}
            result['resources']={'restoration':'HELD','resources_released':False,'cleanup_errors':[]}
            with cli._profile_lock(profile):
                record=read(root/'operation.json')
                if (record.get('phase')!='ADMITTED' or record.get('persistent') is not True
                        or record.get('spec')!=manifest):
                    raise cli.Refused('persistent handoff requires the unchanged original admission')
                record.update(phase='OPEN',opened_utc=utc(),result=deepcopy(result),
                    persistent_session={'v':1,'decision':deepcopy(decision),'binding':context,
                        'source_generation':generation},lifetime=lifetime.receipt())
                lifetime.check()
                handoff_attempted=True  # An uncertain commit is recovery-only, never implicit close/recreate.
                cli._atomic_json(root/'operation.json',record)
            return result
        def public(operation,**parameters):
            if operation in {'probe','actor_probe','mod_script_test_run'}:
                status=call('operation-status','cold_status')
                if (status.get('status')!='RUNNING' or status.get('non_input_at_sample') is not True
                        or any(status.get('launch',{}).get(key)!=launch.get(key) for key in LAUNCH)):
                    raise ValueError('original managed owner/containment changed before a game request')
            return call('public',operation,**parameters)
        baseline=_read_workflow(public,context,generation)
        qualification=(public('owned_domain_qualify') if manifest['workflow']!='read_only' else
                       {'status':'NOT_REQUIRED','scope':'read_only','entry_eligibility':'NOT_REQUESTED'})
        workflow={'read_only':None,PFA1_WORKFLOW:_pfa1_workflow,PFA1_MODEL_WORKFLOW:_pfa1_model_workflow,
            PFA1_NATIVE_WORKFLOW:_pfa1_native_workflow}[manifest['workflow']]
        business=baseline if workflow is None else workflow(public,context,generation)
        result['execution']={'status':_v2_workflow_status(manifest['workflow'],business),
            'result':business,'qualification':qualification}
    except BaseException as error:
        known_no_process = decision.get('kind') in {'NOT_CALLED', 'NO_PROCESS'}
        result['execution'].update(status='REFUSED' if known_no_process else
            'UNKNOWN' if result['creation_calls'] else 'REFUSED', error=repr(error))
        if decision.get('kind') == 'NO_PROCESS':
            result['creation_disposition'] = {'kind': 'VERIFIED_NO_PROCESS',
                'attempt': decision['launch']['desktop'], 'process_created': False,
                'error': decision['launch'].get('error'), 'checked_at_utc': utc()}
        executing=False  # Original-owner status/cleanup does not renew business authority.
        if decision['kind']=='UNRESOLVED':
            try:decision=creation_outcome(call('creation-recovery','cold_status'),selected,status_read=True)
            except BaseException as recovery:result['creation_recovery_error']=repr(recovery)
            if decision['kind']=='UNRESOLVED' and isinstance(error,cli.Refused):
                # Every native creation must first durably append its own launch intent.
                # A refused dispatcher with the exact unchanged predecessor never reached it.
                try:
                    unchanged=_predecessor_v2(loaded)==previous_launch
                    new_intent=loaded['cold_start']['native_world']['intent']
                    if unchanged and (previous_launch or {}).get('desktop')!=new_intent:
                        decision={'kind':'NOT_CALLED'}
                        result['creation_disposition']={'kind':'NO_NEW_LAUNCH_INTENT',
                            'intent':new_intent,'previous_attempt':(previous_launch or {}).get('desktop'),
                            'checked_at_utc':utc(),'dispatcher_refused':True}
                        result['execution']['status']='REFUSED'
                except BaseException as observation_error:
                    result['creation_disposition_error']=repr(observation_error)
    finally:
        executing=False
        if not handoff_attempted:result['resources']=_finalize_v2(decision,call)
        else:result.setdefault('resources',{'restoration':'HELD_OR_UNKNOWN','resources_released':False})
        result['finished_utc']=utc()
    return result


_persistent_hosts = {}
_persistent_hosts_lock = threading.Lock()


def _host_controller(profile, launch, done, state):
    """Keep original in-process custody; only an explicit close or root exit starts recovery."""
    import cli,owned_process_group
    attempt=launch['desktop']
    try:
        while True:
            try:
                record=read(_runtime_root(profile)/'operation.json')  # Atomic snapshot; idle reads own no writer marker.
                if ((record.get('persistent_session') or {}).get('decision',{}).get('owner',{}).get('attempt')!=attempt):
                    raise cli.Refused('original host session changed; preserve its native custody')
                if record.get('phase') in {'CLOSED','CLOSE_UNKNOWN','FINISHED'}:return
                if record.get('phase')=='OPEN':
                    request=record.get('host_close_request')
                    root_exited=not owned_process_group.root_running(launch)
                    if request is not None:
                        if request.get('expected_attempt')!=attempt:
                            raise cli.Refused('host close request differs from original owner')
                        if datetime.now(timezone.utc)>=datetime.fromisoformat(request['deadline_at_utc']):
                            state['error']='original host close request expired; no renewed effect'
                            return
                    if request is not None or root_exited:
                        _persistent_close_local(profile,expected_attempt=attempt)
                        return
            except cli.Refused as error:
                # A live original driver owns the record/slot; never steal it or publish a replacement.
                state['last_wait']=str(error)
            if done.wait(.1):return
    except BaseException as error:
        state['error']=repr(error)
    finally:done.set()


def _attach_monitor(profile, record):
    """Persist the diagnostic identity before starting a resource in this host."""
    import cli
    try:
        original = record.get('monitor') or {}
        if original.get('monitor_id'):
            # Reopening Game custody never resets/restarts an explicitly stopped monitor.
            result = cli.dispatch('monitor_status', profile, monitor_id=original['monitor_id'])
        else:
            result = cli.dispatch('monitor_start', profile, start_at='beginning')
        monitor = {key: result[key] for key in ('monitor_id', 'phase', 'status', 'reason') if key in result}
    except Exception as error:
        monitor = {**(record.get('monitor') or {}), 'status': 'UNAVAILABLE', 'error': repr(error)}
    with cli._profile_lock(profile):
        path = _runtime_root(profile)/'operation.json'
        current = read(path)
        if (current.get('phase') not in {'ADMITTED', 'OPEN'} or current.get('spec') != record.get('spec')
                or current.get('persistent_session') != record.get('persistent_session')):
            raise cli.Refused('original monitor attachment no longer has its session admission')
        if not monitor.get('monitor_id') and (current.get('monitor') or {}).get('monitor_id'):
            monitor = {**current['monitor'], 'last_attachment_result': monitor}
        current['monitor'] = monitor
        cli._atomic_json(path, current)
    if monitor.get('monitor_id') and monitor.get('phase') == 'ACTIVE':
        cli._monitor_auto(profile, monitor['monitor_id'])
    return current


def _ensure_persistent_host(profile):
    import cli,owned_process_group
    with cli._profile_lock(profile):
        record=read(_runtime_root(profile)/'operation.json')
    if record.get('phase')!='OPEN':return
    launch=record['persistent_session']['decision']['launch']
    if launch.get('owned_process_group') is None:return  # Historical ungrouped sessions retain their semantics.
    if not owned_process_group.host_owns(launch):
        raise cli.Refused('original process group has no custody in this host')
    monitor_error = None
    try:
        record = _attach_monitor(profile, record)
    except BaseException as error:
        monitor_error = error  # Diagnostic startup cannot bypass original Game custody supervision.
    with _persistent_hosts_lock:
        existing=_persistent_hosts.get(profile)
        if existing is not None and existing['thread'].is_alive():
            if monitor_error is not None:
                existing['state']['monitor_start_error'] = repr(monitor_error)
                if not isinstance(monitor_error, Exception):
                    raise monitor_error
            return
        done=threading.Event();state=({'monitor_start_error':repr(monitor_error)} if monitor_error is not None else {})
        thread=threading.Thread(target=_host_controller,args=(profile,launch,done,state),
                                name='ck3rt-owner-'+profile,daemon=True)
        _persistent_hosts[profile]={'thread':thread,'done':done,'state':state,'launch':launch}
        thread.start()
    if monitor_error is not None and not isinstance(monitor_error, Exception):
        raise monitor_error


def wait_cli_session(profile):
    """A CLI open is a foreground owning session; returning would discard native custody."""
    with _persistent_hosts_lock:host=_persistent_hosts.get(profile)
    if host is None:return
    try:
        while not host['done'].wait(.2):pass
    except KeyboardInterrupt:
        persistent_close(profile,expected_attempt=host['launch']['desktop'])
        host['done'].wait(1)


def persistent_open(profile,*,mode,deadline_monotonic=None):
    """Commit a reusable exact-owner session; opening never publishes a business request."""
    value=run(profile,mode=mode,workflow='read_only',deadline_monotonic=deadline_monotonic,persistent=True)
    if value.get('status')=='OPEN':_ensure_persistent_host(profile)
    return value


def persistent_status(profile):
    """Retained binding plus fresh process-only liveness; no publication or automatic recovery."""
    import cli
    # Writers replace this record atomically. A status reader does not own their
    # publication lock; process liveness below is a separate, later sample.
    path=_runtime_root(profile)/'operation.json'
    if not path.exists():return {'status':'NOT_STARTED','profile':profile,'mutation_replayed':False}
    record=read(path)
    if record.get('persistent') is not True:raise cli.Refused('profile belongs to a finite owned workflow')
    original_session=record.get('persistent_session')
    session=None
    if original_session is not None:
        decision=original_session['decision']
        session={**{key:deepcopy(value) for key,value in original_session.items() if key!='decision'},
            'decision':{'kind':decision['kind'],'owner':deepcopy(decision['owner']),
                'launch':{key:decision['launch'][key] for key in LAUNCH}}}
    resources=record.get('result',{}).get('resources') or {}
    value={'status':record['phase'],'profile':profile,'session':session,
        'resources':{key:deepcopy(resources[key]) for key in ('restoration','resources_released',
            'exit_kind','normal_no_save_exit','cleanup_errors','close_calls','force_calls','finalize_calls','recovery_error',
            'owned_process_group', 'monitor')
            if key in resources},'mutation_replayed':False}
    if record.get('monitor') is not None:
        value['monitor'] = deepcopy(record['monitor'])
        if value['monitor'].get('monitor_id'):
            try:
                value['monitor'] = cli.dispatch('monitor_status', profile, monitor_id=value['monitor']['monitor_id'])
            except BaseException as error:
                value['monitor']['status_error'] = repr(error)
    if record.get('phase')=='OPEN':
        try:
            live=cli.dispatch('cold_process_status',profile)
            original=session['decision']['launch']
            value['process']={'status':live.get('status'),'non_input_at_sample':live.get('non_input_at_sample'),
                'same_owner':all(live.get('launch',{}).get(key)==original.get(key) for key in LAUNCH),
                'sampled_utc':utc(),'scope':'RECORDED_CREATION_DESKTOP_ONLY'}
        except BaseException as error:value['process']={'status':'UNKNOWN','error':repr(error)}
    return value


def persistent_admit(profile):
    """Called under the normal per-driver transaction before a session can publish/continue work."""
    import cli
    path=_runtime_root(profile)/'operation.json'
    if not path.exists():return
    record=read(path)
    if record.get('persistent') is not True:return
    if record.get('phase')!='OPEN' or record.get('host_close_request') is not None:
        raise cli.Refused('persistent session is not OPEN for new game requests')
    loaded=cli._load_profile(profile)
    if hashfu((cli.PROFILES/(profile+'.json')).read_bytes())!=record['spec']['profile_sha256']:
        raise cli.Refused('persistent original profile bytes changed')
    state=cli._load_state(profile,loaded)
    session=record['persistent_session'];original=session['decision']['launch']
    if state['cursor']['sources']['debug']['generation']!=session['source_generation']:
        raise cli.Refused('persistent source generation changed; original pending/history retained')
    live=cli._dispatch('cold_process_status',profile,{})
    if (live.get('status')!='RUNNING' or live.get('non_input_at_sample') is not True
            or any(live.get('launch',{}).get(key)!=original.get(key) for key in LAUNCH)):
        raise cli.Refused('persistent original live owner or non-input desktop changed')


def _finish_monitor(profile, record, resources):
    """Stop the original attached diagnostic collector after Game cleanup; retain its history."""
    monitor_id = (record.get('monitor') or {}).get('monitor_id')
    if not monitor_id:
        return
    import cli, monitor_host
    try:
        outcome = monitor_host.stop(cli._monitor_store(profile), monitor_id)
        resources['monitor'] = outcome
        if outcome.get('collector_released') is not True:
            raise ValueError('original automatic monitor collector lease is still held')
    except BaseException as error:
        resources.setdefault('monitor', {}).update(status='UNKNOWN', error=repr(error))
        resources['resources_released'] = False
        resources.setdefault('cleanup_errors', []).append('monitor: ' + repr(error))


def _persistent_close_local(profile,*,expected_attempt):
    """Claim close once, exclude new publication, then use original-owner bounded recovery."""
    import cli
    if not _operation_lock.acquire(blocking=False):raise cli.Refused('original owned operation is active')
    try:
        with cli._profile_lock(profile),cli._profile_lock(cli._driver_lock_id(cli._load_profile(profile))):
            path=_runtime_root(profile)/'operation.json';record=read(path)
            if record.get('persistent') is not True:raise cli.Refused('profile has no persistent session')
            session=record.get('persistent_session') or {}
            decision=session.get('decision') or {}
            if not isinstance(expected_attempt,str) or expected_attempt!=decision.get('owner',{}).get('attempt'):
                raise cli.Refused('close requires this original session expected_attempt')
            already_claimed=record.get('phase')!='OPEN'
            if not already_claimed:
                record.update(phase='CLOSING',close_claimed_utc=utc())
                cli._atomic_json(path,record)
        if already_claimed:return persistent_status(profile)
        def call(label,operation,**parameters):
            return cli.dispatch(operation,profile,**parameters)
        resources=_finalize_v2(decision,call)
        _finish_monitor(profile, record, resources)
        with cli._profile_lock(profile):
            if read(path)!=record:raise cli.Refused('original close claim changed; preserve recovery outcome')
            record['result']['resources']=resources
            record.update(phase='CLOSED' if resources.get('resources_released') is True else 'CLOSE_UNKNOWN',closed_utc=utc())
            cli._atomic_json(path,record)
        return persistent_status(profile)
    finally:_operation_lock.release()


def _custodian_alive(launch):
    """Check the original native-handle host identity without taking over its custody."""
    custodian=launch['owned_process_group']['custodian']
    api=cold_start.Native()
    try:
        try:handle=api.open_process(custodian['pid'])
        except OSError as error:
            if getattr(error,'winerror',None)==87:return False
            raise
        stamps=[cold_start.lifecycle.FILETIME() for _ in range(4)]
        api.checked(api.k32.GetProcessTimes(handle,*[C.byref(stamp) for stamp in stamps]),
                    'GetProcessTimes original custodian')
        created=(stamps[0].high<<32)|stamps[0].low
        return created==custodian['created_filetime'] and api.running(handle)
    finally:
        errors=api.dispose()
        if errors:
            with cold_start._process_group_custody_lock:
                cold_start._process_group_custody[launch['desktop']]=api
            raise ValueError('custodian identity-query handles remain unresolved: '+'; '.join(errors))


def persistent_close(profile,*,expected_attempt):
    """Route a close to the host holding original Job references; never take over numeric handles."""
    import cli,owned_process_group
    with cli._profile_lock(profile):
        path=_runtime_root(profile)/'operation.json';record=read(path)
        if record.get('persistent') is not True:raise cli.Refused('profile has no persistent session')
        decision=(record.get('persistent_session') or {}).get('decision') or {}
        if not isinstance(expected_attempt,str) or expected_attempt!=decision.get('owner',{}).get('attempt'):
            raise cli.Refused('close requires this original session expected_attempt')
        launch=decision['launch'];group=launch.get('owned_process_group')
        original_session=deepcopy(record.get('persistent_session'))
        original_spec=deepcopy(record.get('spec'))
        local=group is None or owned_process_group.host_owns(launch)
        phase=record.get('phase')
    if phase in {'CLOSED','FINISHED'} or (phase=='CLOSE_UNKNOWN' and local):
        return persistent_status(profile)
    if local:return _persistent_close_local(profile,expected_attempt=expected_attempt)
    if not _custodian_alive(launch):
        if group.get('policy')!='host-custody-kill-on-close-no-breakaway-v1' or group.get('assigned') is not True:
            return {'status':'OWNER_EXITED','profile':profile,'resources_released':False,
                    'error':'original host exited without confirmed kernel containment; preserve recovery evidence'}
        with cli._profile_lock('host-exit-'+hashfu(profile.encode())):
            return _recover_host_exit(profile,expected_attempt,original_session,original_spec)
    if phase=='CLOSE_UNKNOWN':return persistent_status(profile)
    with cli._profile_lock(profile):
        record=read(path)
        if (record.get('persistent') is not True or record.get('persistent_session')!=original_session
                or record.get('spec')!=original_spec):
            raise cli.Refused('original owning-host session changed before close request; no mutation')
        if record.get('phase')=='OPEN' and record.get('host_close_request') is None:
            now=datetime.now(timezone.utc)
            record['host_close_request']={'v':1,'id':uuid.uuid4().hex,'expected_attempt':expected_attempt,
                'requested_at_utc':now.isoformat(),'deadline_at_utc':(now+timedelta(seconds=240)).isoformat()}
            cli._atomic_json(path,record)
        request=deepcopy(record.get('host_close_request'))
    if request is None:return persistent_status(profile)
    original= request['id'];deadline=datetime.fromisoformat(request['deadline_at_utc'])
    end=time.monotonic()+max(0,(deadline-datetime.now(timezone.utc)).total_seconds())
    while True:
        current=read(path)  # The owning closer keeps the writer locks; observers use atomic snapshots.
        if current.get('host_close_request',{}).get('id')!=original:
            raise cli.Refused('original host close request changed; no replay')
        if current.get('phase') in {'CLOSED','CLOSE_UNKNOWN'}:return persistent_status(profile)
        if time.monotonic()>=end or datetime.now(timezone.utc)>=deadline:
            return {'status':'UNKNOWN','profile':profile,'host_close_request':request,
                    'resources_released':False,'error':'original owning-host close deadline expired; never replay'}
        time.sleep(min(.1,max(0,end-time.monotonic())))


def _recover_host_exit(profile,expected_attempt,original_session,original_spec):
    """Reconcile kernel host-death containment and restore; no Game input/termination is replayed."""
    import cli
    if not _operation_lock.acquire(blocking=False):raise cli.Refused('original recovery operation is active')
    try:
        with cli._profile_lock(profile),cli._profile_lock(cli._driver_lock_id(cli._load_profile(profile))):
            path=_runtime_root(profile)/'operation.json';record=read(path)
            if (record.get('persistent_session')!=original_session or record.get('spec')!=original_spec
                    or original_session['decision']['owner']['attempt']!=expected_attempt):
                raise cli.Refused('original host-exit recovery binding changed')
            finished=record.get('phase') in {'CLOSED','FINISHED'}
            if not finished:
                prior=record.get('host_exit_recovery')
                if prior is not None:
                    if prior.get('expected_attempt')!=expected_attempt:
                        raise cli.Refused('original host-exit recovery claim differs')
                    old_error=record.get('result',{}).get('resources',{}).get('recovery_error')
                    if old_error is not None:prior.setdefault('previous_errors',[]).append(old_error)
                    prior['reconciled_at_utc']=utc()
                else:
                    record['host_exit_recovery']={'v':1,'claimed_at_utc':utc(),
                        'expected_attempt':expected_attempt,'id':uuid.uuid4().hex}
                record['phase']='RECOVERING_HOST_EXIT'
                cli._atomic_json(path,record)
        if finished:return persistent_status(profile)
        resources=deepcopy(record.get('result',{}).get('resources') or {})
        resources.update(resources_released=False,normal_no_save_exit=False,restoration='UNKNOWN')
        try:
            observed=cli.dispatch('cold_process_status',profile)
            launch=observed.get('launch',{})
            if (observed.get('status') not in {'PROCESS_ABSENT','EXITED'}
                    or any(launch.get(key)!=original_session['decision']['launch'].get(key) for key in LAUNCH)):
                raise ValueError('fresh original-root absence is not established after host exit')
            normal=cold_start.normal_no_save_exit(launch)
            exit_kind=('NORMAL_NO_SAVE_EXIT' if normal else 'FORCED_RECOVERY' if 'force_exit' in launch
                       else 'OWNER_EXIT_KERNEL_CONTAINMENT')
            resources.update(normal_no_save_exit=normal,exit_kind=exit_kind)
            finalized=cli.dispatch('cold_bootstrap_finalize',profile,expected_attempt=expected_attempt)
            group=finalized.get('owned_process_group') or {};boot=finalized.get('bootstrap') or {}
            if (group.get('phase')!='EMPTY' or boot.get('owner')!=original_session['decision']['owner']
                    or boot.get('phase')!='RESTORED' or boot.get('restoration')!='RESTORED'
                    or boot.get('read_lease_held') is not False):
                raise ValueError('original host-exit containment/restoration is incomplete')
            resources.update(resources_released=True,restoration='RESTORED',cleanup_errors=[],
                owned_process_group=deepcopy(group),host_exit_finalization=finalized)
            _finish_monitor(profile, record, resources)
            resources.pop('recovery_error',None)
        except BaseException as error:resources['recovery_error']=repr(error)
        with cli._profile_lock(profile):
            if read(path)!=record:raise cli.Refused('original host-exit recovery claim changed; preserve outcome')
            record['result']['resources']=resources
            record.update(phase='CLOSED' if resources.get('resources_released') else 'CLOSE_UNKNOWN',closed_utc=utc())
            cli._atomic_json(path,record)
        return persistent_status(profile)
    finally:_operation_lock.release()


def _v2_complete(value):
    resources=value.get('resources') or {}
    return (value.get('execution',{}).get('status')=='COMPLETE'
        and resources.get('restoration')=='RESTORED' and resources.get('resources_released') is True
        and resources.get('cleanup_errors')==[]
        and resources.get('exit_kind') in {'NORMAL_NO_SAVE_EXIT','FORCED_RECOVERY'})


def _v2_workflow_status(workflow,result):
    if workflow=='read_only':return 'COMPLETE'
    if workflow==PFA1_MODEL_WORKFLOW:return 'QUALIFICATION_ONLY'
    business=result.get('business') if workflow==PFA1_WORKFLOW else result.get('local_report')
    if not isinstance(business,dict) or business.get('status')=='NOT_RUN':return 'INCOMPLETE'
    return 'COMPLETE' if business.get('status')=='DONE' and business.get('check',{}).get('status')=='PASSED' else 'FAILED'


def main():
    import argparse
    parser=argparse.ArgumentParser();parser.add_argument('--role',choices=('helper','observer'),required=True);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();return role_main(args.role,args.output)


if __name__=='__main__':raise SystemExit(main())
