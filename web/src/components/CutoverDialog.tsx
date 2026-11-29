import { useState } from 'react';
import { api, ApiError, Plan, PlanVm } from '../api';
import { Modal, useDialogs } from './ui';
import { epochToZoned, fmtDate, tzLabel, zonedToEpoch } from '../util';

export const SCHEDULABLE = ['Ready to Cutover', 'Tested', 'Scheduled for Cutover'];

// "Edit cutover settings" (D8b): schedule the cutover of the selected VMs and set what happens around it.
export function CutoverDialog({ plan, vms, onClose, onDone }: { plan: Plan; vms: PlanVm[]; onClose: () => void; onDone: () => void }) {
  const { showError, toast } = useDialogs();
  const tz = plan.schedule.timezone;
  const first = vms[0];
  const s = plan.vm_settings[first.id] || ({} as NonNullable<Plan['vm_settings'][string]>);
  const canSchedule = vms.some((v) => SCHEDULABLE.includes(v.status));
  const [when, setWhen] = useState(first.cutover_at ? epochToZoned(first.cutover_at, tz) : '');
  const [verify, setVerify] = useState(s.final_verify || 'full');
  const [rb, setRb] = useState(s.rollback_source || 'start');
  const [clean, setClean] = useState(!!s.post_cutover_cleanup);
  const [winOn, setWinOn] = useState(!!plan.schedule.cutover_window);
  const [ws, setWs] = useState(plan.schedule.cutover_window?.start || '22:00');
  const [we, setWe] = useState(plan.schedule.cutover_window?.end || '04:00');
  const [busy, setBusy] = useState(false);
  const [blocked, setBlocked] = useState<string[]>([]);
  const at = when ? zonedToEpoch(when, tz) : null;
  const past = at != null && at < Date.now() / 1000 - 60;
  const winBad = winOn && ws === we;
  const label = tz === 'Asia/Jakarta' ? 'WIB' : tzLabel(tz);
  const auto = plan.prep.mode === 'automatic' && !plan.prep.bypass_guest_ops;

  const save = async (schedule: boolean, force = false) => {
    setBusy(true);
    try {
      await api.cutoverSettings(plan.id, {
        vm_ids: vms.map((v) => v.id), cutover_at: schedule ? at : null, schedule, force, final_verify: verify, rollback_source: rb,
        post_cutover_cleanup: clean, edit_window: true, cutover_window: winOn ? { start: ws, end: we } : null,
      });
      toast(schedule ? `Cutover scheduled for ${vms.length} VM${vms.length === 1 ? '' : 's'}` : 'Cutover settings saved');
      onDone(); onClose();
    } catch (e) {
      const a = e as ApiError;
      if (a.status === 409 && a.failing?.length) setBlocked(a.failing); else showError(e, 'Cutover settings');
    } finally { setBusy(false); }
  };

  return (
    <Modal title="Edit cutover settings" width={640} onClose={onClose}
      footer={<>
        <button className="btn" onClick={onClose} disabled={busy}>Cancel</button>
        <button className="btn" id="cutover-save" disabled={busy || winBad} onClick={() => save(false)}>Save settings only</button>
        {blocked.length > 0
          ? <button className="btn danger" id="cutover-sched-force" disabled={busy} onClick={() => save(true, true)}>Schedule anyway (force)</button>
          : <button className="btn primary" id="cutover-schedule" disabled={busy || winBad || !canSchedule || !at || past} onClick={() => save(true)}>Schedule cutover</button>}
      </>}>
      <p className="muted">{vms.length === 1 ? vms[0].name : `${vms.length} VMs: ${vms.map((v) => v.name).join(', ')}`}</p>
      {blocked.length > 0 && <div className="alert bad"><b>Prep-check failed</b><ul className="plain fails">{blocked.map((f) => <li key={f}>{f}</li>)}</ul></div>}
      <h4 className="section">When</h4>
      <div className="sched-row" style={{ marginLeft: 0 }}>
        <input type="datetime-local" aria-label="Cutover date and time" value={when} onChange={(e) => setWhen(e.target.value)} disabled={!canSchedule} />
        <span className="muted">{label} (appliance timezone, {tz})</span>
      </div>
      {!canSchedule && <p className="muted">Only VMs that are Ready to Cutover or Tested can be scheduled. You can still save the settings.</p>}
      {past && <div className="field-error">Pick a time in the future.</div>}
      {first.cutover_postponed_from && first.cutover_at && <p className="warn-text">Postponed from {fmtDate(first.cutover_postponed_from)} to {fmtDate(first.cutover_at)} by the cutover window.</p>}
      <p className="muted small">If the last resync is older than the plan's resync interval ({plan.schedule.resync_minutes} min), a resync runs first. A cutover missed by more than 30 minutes (for example the appliance was down) is not started late; it goes back to Ready to Cutover.</p>

      <label className="cb"><input type="checkbox" checked={winOn} onChange={(e) => setWinOn(e.target.checked)} /> Only start inside a daily cutover window (applies to the whole plan)</label>
      {winOn && (
        <div className="sched-row">
          <input type="time" aria-label="Window start" value={ws} onChange={(e) => setWs(e.target.value)} />
          <span>to</span>
          <input type="time" aria-label="Window end" value={we} onChange={(e) => setWe(e.target.value)} />
          <span className="muted">{label}. Outside it, the cutover is postponed to the next opening.</span>
        </div>)}
      {winBad && <div className="field-error">Start and end must differ.</div>}

      <h4 className="section">Verification</h4>
      <label className="field"><span>Final verify</span>
        <select aria-label="Final verify" value={verify} onChange={(e) => setVerify(e.target.value as typeof verify)}>
          <option value="full">Full: hash the target too (default)</option>
          <option value="sample">Sample: compare a random 1 percent</option>
          <option value="none">None: trust the recorded digests</option>
        </select></label>

      <h4 className="section">Source VM</h4>
      <dl className="kv" style={{ gridTemplateColumns: "150px minmax(0, 1fr)" }}>
        <dt>At cutover</dt><dd>The source VM is always powered off (a copy with the same IP and MAC must never run at the same time).</dd>
        <dt>On rollback</dt><dd>
          <select aria-label="On rollback" style={{ width: "100%" }} value={rb} onChange={(e) => setRb(e.target.value as typeof rb)}>
            <option value="start">Power the source back on (as found before cutover)</option>
            <option value="leave_off">Leave the source powered off</option>
          </select>
          {rb === 'leave_off' && <div className="muted small">Resyncs after a rollback need the source running; start it by hand first.</div>}
        </dd>
        <dt>Rename source</dt><dd className="muted">Not offered: the everRun API has no verified rename call, and the name is how rollback finds the VM.</dd>
        <dt>IP address</dt><dd>{plan.prep.retain_ip ? 'Retained' : 'Not retained'} <span className="muted">(set in the plan, fixed after start)</span></dd>
        <dt>MAC address</dt><dd>{plan.prep.retain_mac ? 'Retained' : 'Not retained'} <span className="muted">(set in the plan, fixed after start)</span></dd>
      </dl>

      <h4 className="section">After cutover</h4>
      <label className="cb"><input type="checkbox" checked={clean} disabled={!auto} onChange={(e) => setClean(e.target.checked)} /> Run the guest cleanup automatically (removes Stratus software on AHV)</label>
      {!auto && <p className="muted small">Needs automatic guest preparation; with manual preparation, run the cleanup script yourself.</p>}
    </Modal>
  );
}
