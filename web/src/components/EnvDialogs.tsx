import { useState } from 'react';
import { api, Provider, ProviderIn, ProviderType, Workload } from '../api';
import { Field, Modal, PasswordInput, Spinner, useDialogs } from './ui';
import { fmtBytes, fmtDate, fmtMem, useLive } from '../util';

export const typeLabel = (t: ProviderType) => (t === 'everrun' ? 'Stratus everRun' : t === 'plans' ? 'Plan files (YAML)' : 'Nutanix AOS');

export function EnvDialog({ existing, onClose, onDone }: { existing?: Provider; onClose: () => void; onDone: () => void }) {
  const { showError, toast } = useDialogs();
  const [type, setType] = useState<ProviderType | ''>(existing?.type || '');
  const [name, setName] = useState(existing?.name || '');
  const [address, setAddress] = useState(existing?.address || '');
  const [username, setUsername] = useState(existing?.username || '');
  const [auth, setAuth] = useState<'password' | 'api_key'>(existing?.auth || 'password');
  const [secret, setSecret] = useState('');
  const [nodes, setNodes] = useState((existing?.node_addresses || []).join(', '));
  const [sshUser, setSshUser] = useState(existing?.ssh_user || 'root');
  const [storage, setStorage] = useState(existing?.storage_path || '/mnt/everrun');
  const [busy, setBusy] = useState(false);
  const everrun = type === 'everrun';
  const files = type === 'plans';
  const nodeList = nodes.split(/[\s,;]+/).filter(Boolean);
  const ok = !!type && name.trim() && address.trim() && (files || (username.trim() && (existing || secret))) && (!everrun || nodeList.length > 0);

  const body = (): ProviderIn => ({
    name: name.trim(), type: type as ProviderType, address: address.trim(), username: files ? '-' : username.trim(),
    password: files ? null : auth === 'password' || everrun ? secret || null : null,
    api_key: !everrun && !files && auth === 'api_key' ? secret || null : null,
    node_addresses: everrun ? nodeList : [],
    ssh_user: everrun ? sshUser.trim() || 'root' : undefined, storage_path: everrun ? storage.trim() || '/mnt/everrun' : undefined,
  });
  const submit = async () => {
    setBusy(true);
    try {
      if (existing) await api.editProvider(existing.id, body()); else await api.addProvider(body());
      toast(existing ? 'Environment updated' : 'Environment added');
      onDone(); onClose();
    } catch (e) { showError(e, existing ? 'Edit Environment' : 'Add Environment'); }
    finally { setBusy(false); }
  };
  return (
    <Modal title={existing ? 'Edit Environment Details' : 'Add Environment'} width={540} onClose={onClose}
      footer={<><button className="btn" onClick={onClose}>Cancel</button>
        <button className="btn primary" disabled={!ok || busy} onClick={submit}>{existing ? 'Save' : 'Add'}</button></>}>
      <h4 className="section">Details</h4>
      <Field label="Select Environment Type">
        <select id="env-type" value={type} disabled={!!existing} onChange={(e) => { setType(e.target.value as ProviderType); setAuth('password'); }}>
          <option value="">Select Environment Type</option>
          <option value="everrun">Stratus everRun</option>
          <option value="aos">Nutanix AOS</option>
          <option value="plans">Plan files (YAML)</option>
        </select>
      </Field>
      {type && (
        <>
          <Field label="Environment Name"><input value={name} placeholder="Enter a friendly display name" onChange={(e) => setName(e.target.value)} /></Field>
          <Field label={everrun ? 'everRun System IP (management address)' : files ? 'Plans directory on the server' : 'Prism Central Address'}>
            <input value={address} placeholder={files ? 'e.g. /home/user/ev2ahv/plans' : 'Enter IP Address or FQDN'} onChange={(e) => setAddress(e.target.value)} /></Field>
          {!files && <Field label="User Name"><input value={username} placeholder="Enter user name" onChange={(e) => setUsername(e.target.value)} /></Field>}
          {!everrun && !files && (
            <div className="field"><span className="field-label">Authentication</span>
              <span className="radios">
                <label><input type="radio" checked={auth === 'password'} onChange={() => setAuth('password')} /> Password</label>
                <label><input type="radio" checked={auth === 'api_key'} onChange={() => setAuth('api_key')} /> API key</label>
              </span></div>
          )}
          {!files && <Field label={!everrun && auth === 'api_key' ? 'API Key' : 'Password'}
            hint={existing ? 'Leave empty to keep the stored secret. Enter it again when an address changes.' : undefined}>
            <PasswordInput value={secret} onChange={setSecret} placeholder={!everrun && auth === 'api_key' ? 'Enter API key' : 'Enter password'} /></Field>}
          {everrun && (
            <Field label="Node addresses" hint="everRun node IPs used for read-only disk access. Separate with commas or spaces.">
              <input value={nodes} placeholder="e.g. 10.0.0.11, 10.0.0.12" onChange={(e) => setNodes(e.target.value)} /></Field>
          )}
          {everrun && (
            <>
              <Field label="Node SSH user" hint="root (default), or a normal account set up with the Least-privilege setup: sudo -n with an exact read-only command list. Open Environment details after saving to get the sudoers snippet.">
                <input value={sshUser} onChange={(e) => setSshUser(e.target.value)} /></Field>
              {sshUser.trim() && sshUser.trim() !== 'root' && (
                <Field label="everRun volume path on the nodes" hint="The account may read files below this path only.">
                  <input value={storage} onChange={(e) => setStorage(e.target.value)} /></Field>)}
            </>
          )}
        </>
      )}
    </Modal>
  );
}

function LeastPrivilege({ env }: { env: Provider }) {
  const { showError } = useDialogs();
  const [user, setUser] = useState(env.ssh_user && env.ssh_user !== 'root' ? env.ssh_user : 'ev2ahv');
  const [doc, setDoc] = useState<{ sudoers: string; commands: string; helper_sha256: string } | null>(null);
  const load = async () => { try { setDoc(await api.leastPrivilege(user, env.storage_path || '/mnt/everrun')); } catch (e) { showError(e, 'Least-privilege setup'); } };
  return (
    <>
      <h4 className="section">Least-privilege setup</h4>
      <p>Use a normal account on the everRun nodes instead of root. It can run only read-only <code>virsh -r</code> commands and this tool's read-only helper on files under {env.storage_path || '/mnt/everrun'} through <code>sudo -n</code>. Nothing is written on the node. Run the commands below once as root on each node, then set this environment's SSH user and add the appliance public key (Health page) to that account.</p>
      <Field label="Account name"><input value={user} onChange={(e) => { setUser(e.target.value); setDoc(null); }} /></Field>
      <button className="btn" onClick={load}>Generate</button>{' '}
      <a className="btn" href="/api/v2/least-privilege/helper">Download ev2ahv_helper.py</a>
      {doc && (<>
        <p>Copy <code>ev2ahv_helper.py</code> to the node first (sha256 {doc.helper_sha256}), then run:</p>
        <pre className="code">{doc.commands}</pre>
        <p>The sudoers file this installs:</p>
        <pre className="code">{doc.sudoers}</pre></>)}
    </>
  );
}

export function EnvView({ env, onClose }: { env: Provider; onClose: () => void }) {
  const { data, loading } = useLive<Workload[]>(async () => (env.role === 'source' ? (await api.workloads(env.id)).entities : []), [env.id]);
  return (
    <Modal title={`Environment Details: ${env.name}`} width={820} onClose={onClose} footer={<button className="btn primary" onClick={onClose}>OK</button>}>
      <dl className="kv">
        <dt>Environment Type</dt><dd>{typeLabel(env.type)}</dd>
        <dt>Name</dt><dd>{env.name}</dd>
        <dt>Address</dt><dd>{env.address}</dd>
        <dt>User Name</dt><dd>{env.username} ({env.auth === 'api_key' ? 'API key' : 'password'})</dd>
        <dt>Status</dt><dd>{env.status}{env.error ? ` (${env.error})` : ''}</dd>
        <dt>Version</dt><dd>{env.version || '-'}</dd>
        <dt>Last refreshed</dt><dd>{fmtDate(env.last_refreshed)}</dd>
        {env.role === 'source' && <><dt>Node addresses</dt><dd>{env.node_addresses.join(', ') || '-'}</dd><dt>Node SSH user</dt><dd>{env.ssh_user || 'root'}{env.ssh_user && env.ssh_user !== 'root' ? ' (sudo -n, exact read-only allowlist)' : ''}</dd></>}
        {env.role === 'target' && <>
          <dt>Clusters</dt><dd>{env.clusters.map((c) => c.name).join(', ') || '-'}</dd>
          <dt>Containers</dt><dd>{env.containers.map((c) => c.name).join(', ') || '-'}</dd>
          <dt>Subnets</dt><dd>{env.subnets.map((c) => c.name).join(', ') || '-'}</dd></>}
      </dl>
      {env.type === 'everrun' && <LeastPrivilege env={env} />}
      {env.role === 'source' && (
        <>
          <h4 className="section">VMs ({env.vm_count})</h4>
          {loading ? <Spinner /> : (
            <div className="table-wrap small-table"><table className="grid"><thead><tr>
              <th>Name</th><th>OS</th><th>Availability</th><th>Power State</th><th>vCPU(s)</th><th>Memory</th><th>Storage</th></tr></thead>
              <tbody>{(data || []).map((w) => (
                <tr key={w.id}><td>{w.name}</td><td>{w.os_name}</td><td>{w.availability || '-'}</td><td>{w.power_state}</td>
                  <td>{w.vcpus}</td><td>{fmtMem(w.memory_mib)}</td><td>{fmtBytes(w.total_bytes)}</td></tr>))}</tbody></table></div>
          )}
        </>
      )}
    </Modal>
  );
}
