import { FormEvent, useEffect, useRef, useState } from 'react';
import { browserLocalPersistence, createUserWithEmailAndPassword, onAuthStateChanged, setPersistence, signInWithEmailAndPassword, signOut, User } from 'firebase/auth';
import { auth } from './firebase';
import { apiRequest, uploadToSignedUrl } from './api';
import './styles.css';

type Job = { job_id: string; media_id?: string; status: string; step: string; progress: number; error_message?: string | null; analysis_summary?: string | null };
type UploadSession = { session_id: string; upload_url: string; headers: { 'Content-Type': string } };
type Media = { media_id: string };
type Artifact = { download_url: string; expires_in_seconds: string };
type AgentCredential = { key_id: string; name: string; scopes: string[]; created_at: string | null; expires_at: string | null; revoked_at: string | null; last_used_at: string | null; key_hint: string };
type CreatedAgentKey = { key: string; warning: string; credential: AgentCredential };
const audioMimeTypes: Record<string, string> = {
  mp3: 'audio/mpeg', m4a: 'audio/mp4', mp4: 'audio/mp4', wav: 'audio/wav',
  aac: 'audio/aac', flac: 'audio/flac', ogg: 'audio/ogg', opus: 'audio/opus',
  webm: 'audio/webm', wma: 'audio/x-ms-wma', aiff: 'audio/aiff', aif: 'audio/aiff',
  amr: 'audio/amr', caf: 'audio/x-caf', mka: 'audio/x-matroska', mkv: 'video/x-matroska',
};
function getUploadContentType(file: File): string {
  const browserType = file.type.trim().toLowerCase();
  if (browserType === 'audio/x-m4a' || browserType === 'audio/m4a') return 'audio/mp4';
  if (browserType && browserType !== 'application/octet-stream') return browserType;
  const extension = file.name.split('.').pop()?.toLowerCase() ?? '';
  return audioMimeTypes[extension] ?? 'application/octet-stream';
}
const agentScopes = ['media:read', 'media:write', 'jobs:read', 'jobs:write', 'transcripts:read', 'analysis:write', 'exports:read', 'webhooks:write'];
const terminal = ['completed', 'partially_completed', 'failed', 'cancelled'];

export default function App() {
  const [user, setUser] = useState<User | null>(null);
  const [authReady, setAuthReady] = useState(false);
  const [authMode, setAuthMode] = useState<'login' | 'register'>('login');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [authError, setAuthError] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [job, setJob] = useState<Job | null>(null);
  const [message, setMessage] = useState('Choose an audio or video file to begin.');
  const [busy, setBusy] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [artifactUrls, setArtifactUrls] = useState<Record<string, string>>({});
  const [resultsError, setResultsError] = useState('');
  const [transcript, setTranscript] = useState('');
  const [analysis, setAnalysis] = useState('');
  const [agentKeys, setAgentKeys] = useState<AgentCredential[]>([]);
  const [agentName, setAgentName] = useState('My AI agent');
  const [selectedScopes, setSelectedScopes] = useState<string[]>(['media:read', 'jobs:read', 'transcripts:read']);
  const [newAgentKey, setNewAgentKey] = useState('');
  const [agentError, setAgentError] = useState('');
  const [agentBusy, setAgentBusy] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);

  useEffect(() => {
    let active = true;
    void setPersistence(auth, browserLocalPersistence).catch((error) => setAuthError(error.message));
    const unsubscribe = onAuthStateChanged(auth, (nextUser) => { if (active) { setUser(nextUser); setAuthReady(true); } });
    return () => { active = false; unsubscribe(); };
  }, []);

  async function authenticate(event: FormEvent) {
    event.preventDefault(); setAuthError('');
    try {
      await setPersistence(auth, browserLocalPersistence);
      if (authMode === 'register') await createUserWithEmailAndPassword(auth, email, password);
      else await signInWithEmailAndPassword(auth, email, password);
    } catch (error) { setAuthError(error instanceof Error ? error.message : 'Authentication failed.'); }
  }

  useEffect(() => {
    if (!user) return;
    let active = true;
    void user.getIdToken().then((token) => apiRequest<{ keys: AgentCredential[] }>('/agent-keys', token)).then((result) => { if (active) setAgentKeys(result.keys); }).catch((error) => { if (active) setAgentError(error instanceof Error ? error.message : 'Could not load agent keys.'); });
    return () => { active = false; };
  }, [user]);

  async function createAgentKey() {
    if (!user) return;
    setAgentBusy(true); setAgentError(''); setNewAgentKey('');
    try {
      const result = await apiRequest<CreatedAgentKey>('/agent-keys', await user.getIdToken(), { method: 'POST', body: JSON.stringify({ name: agentName, scopes: selectedScopes }) });
      setNewAgentKey(result.key); setAgentKeys((keys) => [result.credential, ...keys]);
    } catch (error) { setAgentError(error instanceof Error ? error.message : 'Could not create agent key.'); }
    finally { setAgentBusy(false); }
  }

  async function revokeAgentKey(keyId: string) {
    if (!user || !window.confirm('Revoke this agent key? Any agent using it will immediately lose access.')) return;
    setAgentBusy(true); setAgentError('');
    try { await apiRequest<void>(`/agent-keys/${encodeURIComponent(keyId)}`, await user.getIdToken(), { method: 'DELETE' }); setAgentKeys((keys) => keys.map((key) => key.key_id === keyId ? { ...key, revoked_at: new Date().toISOString() } : key)); }
    catch (error) { setAgentError(error instanceof Error ? error.message : 'Could not revoke agent key.'); }
    finally { setAgentBusy(false); }
  }

  async function start() {
    if (!user || !file) return;
    setBusy(true); setUploadProgress(0); setMessage('Preparing secure upload…'); setJob(null); setArtifactUrls({}); setTranscript(''); setAnalysis(''); setResultsError('');
    try {
      const idToken = await user.getIdToken();
      const session = await apiRequest<UploadSession>('/media/uploads', idToken, { method: 'POST', body: JSON.stringify({ filename: file.name, content_type: getUploadContentType(file), size_bytes: file.size }) });
      await uploadToSignedUrl(session.upload_url, file, session.headers['Content-Type'], setUploadProgress);
      const media = await apiRequest<Media>(`/media/uploads/${session.session_id}/confirm`, idToken, { method: 'POST' });
      const created = await apiRequest<Job>('/jobs', idToken, { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() }, body: JSON.stringify({ media_id: media.media_id, job_type: 'transcription_analysis' }) });
      setJob({ ...created, media_id: media.media_id }); setMessage('Upload complete. Your job is queued.');
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Request failed.'); }
    finally { setBusy(false); }
  }

  useEffect(() => {
    if (!user || !job || terminal.includes(job.status)) return;
    let active = true;
    const timer = window.setInterval(async () => {
      try { const updated = await apiRequest<Job>(`/jobs/${job.job_id}`, await user.getIdToken()); if (active) setJob((current) => current?.job_id === updated.job_id ? { ...updated, media_id: current.media_id } : current); }
      catch { /* keep polling through transient network failures */ }
    }, 3000);
    return () => { active = false; window.clearInterval(timer); };
  }, [user, job?.job_id, job?.status]);

  useEffect(() => {
    if (!user || !job || !['completed', 'partially_completed'].includes(job.status)) return;
    let active = true;
    const load = async (name: string) => {
      try {
        const result = await apiRequest<Artifact>(`/jobs/${job.job_id}/artifacts/${name}`, await user.getIdToken());
        if (!active) return;
        setArtifactUrls((current) => ({ ...current, [name]: result.download_url }));
        if (name === 'transcript' || name === 'analysis-markdown') {
          const response = await fetch(result.download_url);
          if (!response.ok) throw new Error(`Could not load ${name} (${response.status}).`);
          const text = await response.text();
          if (active) name === 'transcript' ? setTranscript(text) : setAnalysis(text);
        }
      } catch (error) { if (active && !(error instanceof Error && error.message.includes('(409)'))) setResultsError(error instanceof Error ? error.message : 'Could not load results.'); }
    };
    void load('transcript'); void load('transcript-json'); void load('analysis'); void load('analysis-markdown');
    return () => { active = false; };
  }, [user, job?.job_id, job?.status]);

  async function cancelJob() {
    if (!user || !job) return;
    setBusy(true);
    try { setJob(await apiRequest<Job>(`/jobs/${job.job_id}/cancel`, await user.getIdToken(), { method: 'POST' })); setMessage('Cancellation requested.'); }
    catch (error) { setMessage(error instanceof Error ? error.message : 'Could not cancel job.'); }
    finally { setBusy(false); }
  }

  async function retryJob() {
    if (!user || !job?.media_id) return;
    setBusy(true); setMessage('Retrying with a new job…');
    try { const created = await apiRequest<Job>('/jobs', await user.getIdToken(), { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() }, body: JSON.stringify({ media_id: job.media_id, job_type: 'transcription_analysis' }) }); setJob({ ...created, media_id: job.media_id }); }
    catch (error) { setMessage(error instanceof Error ? error.message : 'Could not retry job.'); }
    finally { setBusy(false); }
  }

  if (!authReady) return <main className="shell"><p role="status">Restoring your secure session…</p></main>;
  if (!user) return <main className="shell auth-shell"><section className="card"><p className="eyebrow">AMVO AI</p><h1>Private media intelligence.</h1><form onSubmit={authenticate} className="auth-form"><label>Email<input type="email" autoComplete="email" required value={email} onChange={(event) => setEmail(event.target.value)} /></label><label>Password<input type="password" autoComplete={authMode === 'login' ? 'current-password' : 'new-password'} minLength={6} required value={password} onChange={(event) => setPassword(event.target.value)} /></label><button type="submit">{authMode === 'login' ? 'Sign in' : 'Create account'}</button></form><button className="link-button" onClick={() => { setAuthMode(authMode === 'login' ? 'register' : 'login'); setAuthError(''); }}>{authMode === 'login' ? 'New here? Create an account' : 'Already registered? Sign in'}</button>{authError && <p className="error" role="alert">{authError}</p>}</section></main>;

  return <main className="shell"><header className="topbar"><div><p className="eyebrow">AMVO AI / workspace</p><h1>Transcribe and understand.</h1><p className="muted">Signed in as {user.email ?? user.uid}</p></div><button className="secondary" onClick={() => void signOut(auth)}>Sign out</button></header><section className="card"><h2>Agent API keys</h2><form className="key-form" onSubmit={(event) => { event.preventDefault(); void createAgentKey(); }}><label>Key name<input required maxLength={80} value={agentName} onChange={(event) => setAgentName(event.target.value)} /></label><fieldset><legend>Permissions</legend><div className="scope-grid">{agentScopes.map((scope) => <label key={scope}><input type="checkbox" checked={selectedScopes.includes(scope)} onChange={(event) => setSelectedScopes((current) => event.target.checked ? [...current, scope] : current.filter((item) => item !== scope))} />{scope}</label>)}</div></fieldset><button disabled={agentBusy || selectedScopes.length === 0}>{agentBusy ? 'Working…' : 'Generate API key'}</button></form>{newAgentKey && <div className="key-reveal" role="status"><strong>Copy this key now — it cannot be viewed again.</strong><div className="key-copy"><code>{newAgentKey}</code><button type="button" className="secondary" onClick={() => void navigator.clipboard.writeText(newAgentKey)}>Copy key</button></div></div>}{agentError && <p className="error" role="alert">{agentError}</p>}{agentKeys.length > 0 && <div className="key-list">{agentKeys.map((key) => <div className="key-item" key={key.key_id}><div><strong>{key.name}</strong><p className="hint">amvo_agent_…{key.key_hint} · {key.scopes.join(', ')}</p><span className={key.revoked_at ? 'error' : 'status'}>{key.revoked_at ? 'Revoked' : 'Active'}</span>{key.last_used_at && <span className="hint"> · Last used {new Date(key.last_used_at).toLocaleString()}</span>}</div><button className="secondary" disabled={agentBusy || !!key.revoked_at} onClick={() => void revokeAgentKey(key.key_id)}>Revoke</button></div>)}</div>}</section><section className="card"><h2>New analysis</h2><label className="drop" htmlFor="media-file"><span>{file ? file.name : 'Choose audio or video'}</span><input id="media-file" ref={fileInput} type="file" accept="audio/*,video/*,.mp3,.m4a,.mp4,.wav,.aac,.flac,.ogg,.opus,.webm,.wma,.aiff,.aif,.amr,.caf,.mka,.mkv" onChange={(event) => setFile(event.target.files?.[0] ?? null)} /></label><button disabled={!file || busy} onClick={start}>{busy ? 'Working…' : 'Start analysis'}</button>{busy && uploadProgress > 0 && <div className="upload-state"><div className="row"><span>Uploading</span><span>{uploadProgress}%</span></div><progress aria-label="Upload progress" max="100" value={uploadProgress} /></div>}<p className="message" role="status">{message}</p></section>{job && <section className="card" aria-live="polite"><div className="row"><h2>Job status</h2><strong className="status">{job.status.replace(/_/g, ' ')}</strong></div><div className="progress" role="progressbar" aria-label="Job progress" aria-valuemin={0} aria-valuemax={100} aria-valuenow={job.progress}><i style={{ width: `${job.progress}%` }} /></div><p className="muted">{job.step.replace(/_/g, ' ')} · {job.progress}%</p>{!terminal.includes(job.status) && <button className="secondary" disabled={busy} onClick={cancelJob}>Cancel job</button>}{job.analysis_summary && <p>{job.analysis_summary}</p>}{job.error_message && <div className="notice"><p className="error">{job.error_message}</p>{job.media_id && <button disabled={busy} onClick={retryJob}>Retry analysis</button>}</div>}{resultsError && <p className="error" role="alert">{resultsError}</p>}{Object.entries({ transcript: 'Transcript text', 'transcript-json': 'Transcript JSON', analysis: 'Analysis JSON', 'analysis-markdown': 'Analysis report' }).map(([key, label]) => artifactUrls[key] && <a className="download" key={key} href={artifactUrls[key]} target="_blank" rel="noreferrer">Download {label}</a>)}{transcript && <article className="result"><h3>Transcript</h3><pre>{transcript}</pre></article>}{analysis && <article className="result"><h3>Analysis</h3><pre>{analysis}</pre></article>}</section>}</main>;
}
