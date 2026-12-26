"""Explicit cold restart of an ambiguous legacy STOP under the original lock.

This is an operator control, not automatic semantic recovery. A crash between
state and activation replacement leaves original readers denied by generation
mismatch. The same operation can complete only from its sealed exact intent.
"""
import hashlib,json,os,re,stat,time
from pathlib import Path
from app.services import kiwoom_global_lane as protocol

CONTRACT='operator-acknowledged-legacy-cold-restart-v1'

def _sha(raw):return hashlib.sha256(raw).hexdigest()

def _seal(path,raw):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        if os.write(fd,raw)!=len(raw):raise ValueError('epoch_archive_short_write')
        os.fsync(fd)
    finally:os.close(fd)
    fd=os.open(path.parent,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)

def _raw(path):
    protocol._private(path)
    return path.read_bytes()

def acknowledge_cold_restart(root, *, operation_id, expected_state_sha256,
        expected_activation_sha256, expected_lock_identity, operator_message_sha256,
        account_exclusive_confirmed, quiet_pids, explicit_approval=False, _crash_at=None):
    """Do not call until current host/process/ledger admission has been reviewed.

    No credential, HTTP or service operation. Inputs are frozen by the trusted
    local operator entrypoint, not accepted from a source or model payload.
    """
    if (explicit_approval is not True or account_exclusive_confirmed is not True
            or not re.fullmatch(r'[a-zA-Z0-9_-]{8,80}',operation_id)
            or any(not re.fullmatch(r'[0-9a-f]{64}',s) for s in
                   (expected_state_sha256,expected_activation_sha256,operator_message_sha256))):
        raise ValueError('epoch_explicit_operator_admission_required')
    root=Path(root).absolute();protocol._private(root,True)
    # Constructor checks the real boot and implementation. During an interrupted
    # transition activation remains the prior valid activation until last commit.
    lane=protocol.GlobalKiwoomLane(root)
    if tuple(expected_lock_identity)!=lane.lock_identity:raise ValueError('epoch_lock_changed')
    fd=lane._open()
    try:
        if not lane._try_lock(fd):raise ValueError('epoch_live_lock_busy')
        archive=root/'operator-epochs'
        if not archive.exists():archive.mkdir(mode=0o700)
        protocol._private(archive,True)
        journal=archive/operation_id
        state_raw=_raw(root/'state.json');activation_raw=_raw(root/'activation.json')
        if journal.exists():
            protocol._private(journal,True)
            intent=json.loads(_raw(journal/'intent.json'))
            if (intent['operator_message_sha256']!=operator_message_sha256
                    or intent['old_state_sha256']!=expected_state_sha256
                    or intent['old_activation_sha256']!=expected_activation_sha256
                    or tuple(intent['lock_identity'])!=lane.lock_identity):
                raise ValueError('epoch_intent_identity_changed')
            old_state=_raw(journal/'state.json');old_activation=_raw(journal/'activation.json')
            if _sha(old_state)!=expected_state_sha256 or _sha(old_activation)!=expected_activation_sha256:
                raise ValueError('epoch_archive_hash_mismatch')
            new_state=json.dumps(intent['new_state'],sort_keys=True,allow_nan=False).encode()
            new_activation=json.dumps(intent['new_activation'],sort_keys=True,allow_nan=False).encode()
            if (journal/'complete.json').exists():
                if state_raw!=new_state or activation_raw!=new_activation:
                    raise ValueError('epoch_already_used_state_moved')
                return json.loads(_raw(journal/'complete.json'))
            if state_raw not in (old_state,new_state) or activation_raw not in (old_activation,new_activation):
                raise ValueError('epoch_interrupted_state_unknown')
        else:
            if _sha(state_raw)!=expected_state_sha256 or _sha(activation_raw)!=expected_activation_sha256:
                raise ValueError('epoch_stop_hash_mismatch')
            state=protocol._read(root/'state.json')
            if (not state['halted'] or state['in_flight'] or state['boot_identity']!=protocol.boot_identity()
                    or state['generation']!=lane.activation['generation'] or state['protocol']!=protocol.PROTOCOL):
                raise ValueError('epoch_not_quiet_halted_generation')
            # The last owner PID is always included, even if the caller omitted it.
            for pid in set(quiet_pids)|{state['pid']}:
                if type(pid) is not int or pid<=0:raise ValueError('epoch_pid_invalid')
                try:os.kill(pid,0)
                except ProcessLookupError:pass
                else:raise ValueError('epoch_prior_process_live_or_unknown')
            journal.mkdir(mode=0o700)
            _seal(journal/'state.json',state_raw);_seal(journal/'activation.json',activation_raw)
            next_activation=dict(lane.activation,generation='operator-'+operation_id)
            next_state=dict(state,generation=next_activation['generation'],halted=False,in_flight=False,pid=os.getpid())
            # Keep last_end and sequence; neither pacing nor usage history resets.
            intent=dict(contract=CONTRACT,reason='OPERATOR_ACKNOWLEDGED_LEGACY_CAUSE_AMBIGUOUS',
                old_state_sha256=expected_state_sha256,old_activation_sha256=expected_activation_sha256,
                operator_message_sha256=operator_message_sha256,lock_identity=list(lane.lock_identity),
                old_generation=state['generation'],old_sequence=state['sequence'],new_state=next_state,
                new_activation=next_activation,created_at=time.time())
            _seal(journal/'intent.json',json.dumps(intent,sort_keys=True).encode())
        if intent['new_state']['boot_identity']!=protocol.boot_identity():
            raise ValueError('epoch_boot_changed')
        original=json.loads(_raw(journal/'state.json'))
        for pid in set(quiet_pids)|{original['pid']}:
            try:os.kill(pid,0)
            except ProcessLookupError:pass
            else:raise ValueError('epoch_prior_process_live_or_unknown')
        # Stale pre-restart participants retain the old activation and are denied.
        # All mutation is through the original durable atomic writer and OS lock.
        if _crash_at=='before_state':raise RuntimeError('epoch_injected_crash_before_state')
        protocol._atomic(root/'state.json',intent['new_state'])
        if _crash_at=='after_state':raise RuntimeError('epoch_injected_crash_after_state')
        protocol._atomic(root/'activation.json',intent['new_activation'])
        if _crash_at=='after_activation':raise RuntimeError('epoch_injected_crash_after_activation')
        receipt=dict(contract=CONTRACT,status='NEW_EPOCH_COMMITTED',reason=intent['reason'],
            old_generation=intent['old_generation'],new_generation=intent['new_activation']['generation'],
            old_STOP_preserved=True,old_sequence=intent['old_sequence'],new_sequence=intent['new_state']['sequence'],
            old_state_sha256=expected_state_sha256,lock_identity=list(lane.lock_identity),
            transport_policy_unchanged=True,semantic_only_proven=False,HTTP=0)
        _seal(journal/'complete.json',json.dumps(receipt,sort_keys=True).encode())
        return receipt
    finally:os.close(fd)


def acknowledge_clean_boot_restart(root, *, operation_id, expected_state_sha256,
        expected_activation_sha256, expected_lock_identity, operator_message_sha256,
        account_exclusive_confirmed, quiet_pids, explicit_approval=False, _crash_at=None):
    """Rebind ONLY a demonstrably clean prior boot using the existing operator path.

    The trusted local operator must first quiesce all participants, verify current
    dispatch/lease/usage ledgers and same-account exclusion, and confirm the same
    host/storage/implementation. Old PID numbers are not current-boot identities.
    This is not invoked by a request, model, normal lane constructor or AUTO retry.
    """
    import fcntl
    import math
    import uuid

    contract = 'operator-acknowledged-clean-boot-restart-v1'
    quiet_pids = tuple(quiet_pids)
    if (explicit_approval is not True or account_exclusive_confirmed is not True
            or not re.fullmatch(r'[a-zA-Z0-9_-]{8,80}', operation_id)
            or any(not re.fullmatch(r'[0-9a-f]{64}', s) for s in
                   (expected_state_sha256, expected_activation_sha256, operator_message_sha256))):
        raise ValueError('epoch_explicit_operator_admission_required')

    def boot_uuid(value):
        try:
            return isinstance(value, str) and str(uuid.UUID(value)) == value
        except (ValueError, TypeError, AttributeError):
            return False

    def require_quiet():
        # These are observed CURRENT-boot participants, not the archived PID.
        for pid in quiet_pids:
            if type(pid) is not int or pid <= 0:
                raise ValueError('epoch_pid_invalid')
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            raise ValueError('epoch_current_process_live_or_unknown')

    def encode(value):
        return json.dumps(value, sort_keys=True, allow_nan=False).encode()

    root = Path(root).absolute()
    protocol._private(root, True)
    boot = protocol.boot_identity()
    code = _sha(Path(protocol.__file__).read_bytes())
    if not boot_uuid(boot):
        raise ValueError('epoch_current_boot_invalid')
    lock = root/'lane.lock'
    st = protocol._private(lock)
    identity = (st.st_dev, st.st_ino)
    if tuple(expected_lock_identity) != identity:
        raise ValueError('epoch_lock_changed')
    # The old constructor cannot be used: its fail-closed boot gate is correct.
    # Use the SAME inode and flock, never a replacement file or alternate lane.
    fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
    try:
        def check_lock():
            held = os.fstat(fd)
            named = protocol._private(lock)
            if (held.st_dev, held.st_ino) != identity or (named.st_dev, named.st_ino) != identity:
                raise ValueError('epoch_lock_changed')

        check_lock()
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('epoch_live_lock_busy') from exc
        check_lock()
        require_quiet()

        archive = root/'operator-epochs'
        if not archive.exists():
            archive.mkdir(mode=0o700)
        protocol._private(archive, True)
        journal = archive/operation_id
        state_raw = _raw(root/'state.json')
        activation_raw = _raw(root/'activation.json')
        existing = journal.exists()
        if existing:
            protocol._private(journal, True)
            original_state = _raw(journal/'state.json')
            original_activation = _raw(journal/'activation.json')
        else:
            original_state, original_activation = state_raw, activation_raw
        if (_sha(original_state) != expected_state_sha256
                or _sha(original_activation) != expected_activation_sha256):
            raise ValueError('epoch_stop_hash_mismatch')

        old_state, old_activation = json.loads(original_state), json.loads(original_activation)
        if (not isinstance(old_activation, dict)
                or set(old_activation) != {'protocol', 'generation', 'boot_identity', 'implementation_sha256'}
                or old_activation['protocol'] != protocol.PROTOCOL
                or old_activation['implementation_sha256'] != code
                or not isinstance(old_activation['generation'], str) or not old_activation['generation']
                or not boot_uuid(old_activation['boot_identity'])
                or old_activation['boot_identity'] == boot):
            raise ValueError('epoch_not_verified_prior_boot')
        if (not isinstance(old_state, dict)
                or set(old_state) != {'protocol', 'generation', 'boot_identity', 'last_end',
                                     'in_flight', 'halted', 'sequence', 'pid'}
                or old_state['protocol'] != protocol.PROTOCOL
                or old_state['generation'] != old_activation['generation']
                or old_state['boot_identity'] != old_activation['boot_identity']
                or old_state['halted'] is not False or old_state['in_flight'] is not False
                or type(old_state['sequence']) is not int or old_state['sequence'] < 0
                or type(old_state['pid']) is not int or old_state['pid'] < 0
                or (old_state['last_end'] is not None
                    and (type(old_state['last_end']) not in (int, float)
                         or not math.isfinite(old_state['last_end']) or old_state['last_end'] < 0))):
            raise ValueError('epoch_prior_boot_not_clean')

        next_activation = dict(old_activation, generation='operator-'+operation_id, boot_identity=boot)
        if next_activation['generation'] == old_activation['generation']:
            raise ValueError('epoch_generation_reused')
        now = time.monotonic()
        if not math.isfinite(now) or now < 0:
            raise ValueError('epoch_current_clock_invalid')
        binding = dict(contract=contract, reason='OPERATOR_ACKNOWLEDGED_CLEAN_PRIOR_BOOT',
            old_state_sha256=expected_state_sha256, old_activation_sha256=expected_activation_sha256,
            operator_message_sha256=operator_message_sha256, lock_identity=list(identity),
            old_generation=old_state['generation'], old_sequence=old_state['sequence'],
            new_activation=next_activation)

        if existing:
            intent = json.loads(_raw(journal/'intent.json'))
            if any(intent.get(key) != value for key, value in binding.items()):
                raise ValueError('epoch_intent_identity_changed')
            next_state = intent['new_state']
            if (type(next_state.get('pid')) is not int or next_state['pid'] <= 0
                    or type(next_state.get('last_end')) not in (int, float)
                    or not math.isfinite(next_state['last_end']) or not 0 <= next_state['last_end'] <= now
                    or next_state != dict(old_state, generation=next_activation['generation'],
                       boot_identity=boot, pid=next_state['pid'], last_end=next_state['last_end'])):
                raise ValueError('epoch_intent_state_changed')
        else:
            # The old monotonic reference cannot be reused across a reboot.
            # Retain its exact value in the archive; the current clock starts a
            # fresh conservative spacing interval, NOT a new usage sequence.
            next_state = dict(old_state, generation=next_activation['generation'],
                              boot_identity=boot, pid=os.getpid(), last_end=now)
            intent = dict(binding, new_state=next_state, created_at=time.time())
            journal.mkdir(mode=0o700)
            _seal(journal/'state.json', original_state)
            _seal(journal/'activation.json', original_activation)
            _seal(journal/'intent.json', encode(intent))

        new_state, new_activation = encode(next_state), encode(next_activation)
        if (state_raw, activation_raw) not in ((original_state, original_activation),
                (new_state, original_activation), (new_state, new_activation)):
            raise ValueError('epoch_interrupted_state_unknown')
        if (journal/'complete.json').exists():
            if (state_raw, activation_raw) != (new_state, new_activation):
                raise ValueError('epoch_already_used_state_moved')
            return json.loads(_raw(journal/'complete.json'))
        check_lock()
        require_quiet()
        if protocol.boot_identity() != boot:
            raise ValueError('epoch_boot_changed')
        if (_raw(root/'state.json'), _raw(root/'activation.json')) != (state_raw, activation_raw):
            raise ValueError('epoch_interrupted_state_unknown')
        if _crash_at == 'before_state':
            raise RuntimeError('epoch_injected_crash_before_state')
        if state_raw != new_state:
            protocol._atomic(root/'state.json', next_state)
        if _crash_at == 'after_state':
            raise RuntimeError('epoch_injected_crash_after_state')
        if activation_raw != new_activation:
            protocol._atomic(root/'activation.json', next_activation)
        if _crash_at == 'after_activation':
            raise RuntimeError('epoch_injected_crash_after_activation')
        receipt = dict(binding, status='NEW_BOOT_EPOCH_COMMITTED',
            old_boot_identity=old_activation['boot_identity'], new_boot_identity=boot,
            old_last_end=old_state['last_end'], new_last_end=next_state['last_end'],
            new_generation=next_activation['generation'], new_sequence=next_state['sequence'],
            old_state_preserved=True, transport_policy_unchanged=True, HTTP=0)
        _seal(journal/'complete.json', encode(receipt))
        return receipt
    finally:
        os.close(fd)


def _check_startup_journal(root, operation_id, activation, state, identity):
    """Check automatic recovery evidence while holding the existing Lane lock."""
    import uuid

    archive = root / "operator-epochs"
    active_id = "boot-startup-" + uuid.UUID(activation["boot_identity"]).hex
    automatic = activation["generation"].startswith("operator-boot-startup-")
    current = operation_id == active_id
    if automatic and activation["generation"] != "operator-" + active_id:
        raise ValueError("epoch_startup_receipt_unverified")
    if not os.path.lexists(archive):
        if automatic:
            raise ValueError("epoch_startup_incomplete_operator_review")
        return
    protocol._private(archive, True)
    if not current:
        # A crash before the first atomic replacement leaves the old activation
        # intact. The next boot has another UUID and must not lose that intent.
        for entry in archive.iterdir():
            if not entry.name.startswith("boot-startup-") or entry.name == active_id:
                continue
            protocol._private(entry, True)
            if not (entry / "complete.json").is_file():
                raise ValueError("epoch_startup_incomplete_operator_review")
    if not automatic:
        if os.path.lexists(archive / operation_id):
            raise ValueError("epoch_startup_incomplete_operator_review")
        return

    journal = archive / active_id
    try:
        protocol._private(journal, True)
        receipt = json.loads(_raw(journal / "complete.json"))
        intent = json.loads(_raw(journal / "intent.json"))
        prior_state = _raw(journal / "state.json")
        prior_activation = _raw(journal / "activation.json")
    except FileNotFoundError as exc:
        raise ValueError("epoch_startup_incomplete_operator_review") from exc
    if not isinstance(receipt, dict) or not isinstance(intent, dict):
        raise ValueError("epoch_startup_receipt_unverified")
    old = json.loads(prior_state)
    new = intent.get("new_state")
    lock_id = receipt.get("lock_identity")
    seq = receipt.get("new_sequence")
    # Only the device number can change between boots. Host/volume and
    # inode are independently tied to the operator's standing declaration.
    if (not isinstance(old, dict) or not isinstance(new, dict)
            or receipt.get("status") != "NEW_BOOT_EPOCH_COMMITTED"
            or receipt.get("contract") != "operator-acknowledged-clean-boot-restart-v1"
            or any(intent.get(k) != receipt.get(k) for k in (
                "contract", "reason", "old_state_sha256", "old_activation_sha256",
                "operator_message_sha256", "lock_identity", "old_generation", "old_sequence", "new_activation"))
            or receipt.get("old_state_sha256") != _sha(prior_state)
            or receipt.get("old_activation_sha256") != _sha(prior_activation)
            or receipt.get("new_activation") != activation
            or not isinstance(lock_id, list) or len(lock_id) != 2
            or not all(type(part) is int for part in lock_id)
            or lock_id[1] != identity[1] or (current and lock_id != list(identity))
            or receipt.get("new_boot_identity") != activation["boot_identity"]
            or receipt.get("new_generation") != activation["generation"]
            or new.get("generation") != activation["generation"]
            or new.get("boot_identity") != activation["boot_identity"]
            or type(seq) is not int or seq < 0 or seq != old.get("sequence")
            or seq != new.get("sequence") or seq != intent.get("old_sequence")
            or type(state.get("sequence")) is not int or seq > state["sequence"]):
        raise ValueError("epoch_startup_receipt_unverified")


def _startup_epoch_observation(root):
    """Read both original files under the Lane flock without opening an HTTP slot."""
    import fcntl
    import uuid

    protocol._private(root, True)
    lock = root / "lane.lock"
    expected = protocol._private(lock)
    identity = expected.st_dev, expected.st_ino
    fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("epoch_live_lock_busy") from exc
        held, named = os.fstat(fd), protocol._private(lock)
        if (held.st_dev, held.st_ino) != identity or (named.st_dev, named.st_ino) != identity:
            raise ValueError("epoch_lock_changed")
        state_raw, activation_raw = _raw(root / "state.json"), _raw(root / "activation.json")
        state, activation = json.loads(state_raw), json.loads(activation_raw)
        boot = protocol.boot_identity()
        operation_id = "boot-startup-" + uuid.UUID(boot).hex
        if (not isinstance(state, dict) or not isinstance(activation, dict)
                or activation.get("protocol") != protocol.PROTOCOL
                or activation.get("implementation_sha256") != _sha(Path(protocol.__file__).read_bytes())
                or not isinstance(activation.get("generation"), str) or not activation["generation"]
                or not activation.get("boot_identity")):
            raise ValueError("epoch_startup_activation_unverified")
        if (state.get("protocol") != protocol.PROTOCOL
                or state.get("generation") != activation["generation"]
                or state.get("boot_identity") != activation["boot_identity"]
                or state.get("halted") is not False or state.get("in_flight") is not False):
            error = ValueError("epoch_startup_lane_not_clean")
            # Capture only flags from this observation while the original flock
            # is held. Do not read the state again after another owner can enter.
            error.lane_flags = dict(
                protocol_mismatch=state.get("protocol") != protocol.PROTOCOL,
                generation_mismatch=state.get("generation") != activation["generation"],
                boot_binding_mismatch=state.get("boot_identity") != activation["boot_identity"],
                halted=state.get("halted") if type(state.get("halted")) is bool else None,
                in_flight=state.get("in_flight") if type(state.get("in_flight")) is bool else None)
            raise error
        _check_startup_journal(root, operation_id, activation, state, identity)
        current = activation["boot_identity"] == boot
        if current:
            # The prior equality check is deliberate: _state can STOP a
            # malformed boot binding; this start check must not repair one.
            lane = protocol.GlobalKiwoomLane(root, boot=protocol.boot_identity)
            if lane.activation != activation or lane.lock_identity != identity:
                raise ValueError("epoch_startup_observation_changed")
            lane._state()
        return dict(current=current, boot_identity=boot, prior_boot=activation["boot_identity"],
                    operation_id=operation_id, expected_activation_sha256=_sha(activation_raw),
                    expected_state_sha256=_sha(state_raw), expected_lock_identity=identity)
    finally:
        os.close(fd)


def reconcile_clean_boot_on_operator_startup(root, *, existing_operator_admission=None):
    """Optional hook for the one trusted owner, before admitting collection.

    The existing admission context must hold the host's dispatch/shared
    fences, check the request/usage ledgers and corroborate account exclusion
    for this boot. It returns the existing operator inputs, not a new policy
    or approval format. No proof is inferred from local process absence.
    """
    root = Path(root).absolute()
    observed = _startup_epoch_observation(root)
    if observed["current"]:
        return {"status": "CURRENT_BOOT_NO_OP", "HTTP": 0}
    if existing_operator_admission is None:
        raise ValueError("epoch_startup_existing_admission_unavailable")
    with existing_operator_admission(root, dict(observed)) as approval:
        checked = _startup_epoch_observation(root)
        if checked["current"]:
            return {"status": "CURRENT_BOOT_NO_OP", "HTTP": 0}
        if checked != observed:
            raise ValueError("epoch_startup_observation_changed")
        if (not isinstance(approval, dict) or approval.get("explicit_approval") is not True
                or approval.get("account_exclusive_confirmed") is not True):
            raise ValueError("epoch_startup_existing_admission_unavailable")
        return acknowledge_clean_boot_restart(
            root, operation_id=checked["operation_id"],
            expected_activation_sha256=checked["expected_activation_sha256"],
            expected_state_sha256=checked["expected_state_sha256"],
            expected_lock_identity=checked["expected_lock_identity"],
            operator_message_sha256=approval["operator_message_sha256"],
            account_exclusive_confirmed=approval["account_exclusive_confirmed"],
            quiet_pids=approval["quiet_pids"], explicit_approval=approval["explicit_approval"],
        )
