import { FormEvent, useEffect, useRef, useState } from 'react';
import { browserLocalPersistence, onAuthStateChanged, sendPasswordResetEmail, setPersistence, signInWithEmailAndPassword, signOut, User } from 'firebase/auth';
import { auth } from './firebase';
import { apiRequest, uploadToSignedUrl } from './api';
import './styles.css';

type Job = { job_id: string; media_id?: string; filename?: string; size_bytes?: number; duration_seconds?: number; status: string; step: string; progress: number; error_message?: string | null; created_at?: string; transcript_quality_warnings?: Array<{ code: string; severity: string; message: string; segment?: number }>; transcript_text_object?: string | null; transcript_json_object?: string | null; analysis_object?: string | null; analysis_markdown_object?: string | null };
type UploadSession = { session_id: string; upload_url: string; headers: Record<string, string> };
type Media = { media_id: string };
type AgentCredential = { key_id: string; name: string; scopes: string[]; created_at: string | null; expires_at: string | null; revoked_at: string | null; last_used_at: string | null; key_hint: string };
type CreatedAgentKey = { key: string; warning: string; credential: AgentCredential };
const allowedContentTypes = new Set([
  'audio/mpeg', 'audio/mp4', 'audio/wav', 'audio/x-wav', 'audio/aac', 'audio/flac',
  'audio/ogg', 'audio/opus', 'audio/webm', 'video/mp4', 'video/webm', 'video/quicktime',
  'video/x-matroska',
]);
const audioMimeTypes: Record<string, string> = {
  mp3: 'audio/mpeg', m4a: 'audio/mp4', mp4: 'video/mp4', wav: 'audio/wav',
  aac: 'audio/aac', flac: 'audio/flac', ogg: 'audio/ogg', oga: 'audio/ogg', opus: 'audio/opus',
  webm: 'audio/webm', mov: 'video/quicktime', mkv: 'video/x-matroska',
};
const filePickerAccept = 'audio/mpeg,audio/mp4,audio/wav,audio/x-wav,audio/aac,audio/flac,audio/ogg,audio/opus,audio/webm,video/mp4,video/webm,video/quicktime,video/x-matroska,.mp3,.m4a,.mp4,.wav,.aac,.flac,.ogg,.oga,.opus,.webm,.mov,.mkv';
function getUploadContentType(file: File): string {
  const browserType = file.type.trim().toLowerCase();
  if (browserType === 'audio/x-m4a' || browserType === 'audio/m4a') return 'audio/mp4';
  if (allowedContentTypes.has(browserType)) return browserType;
  const extension = file.name.split('.').pop()?.toLowerCase() ?? '';
  return audioMimeTypes[extension] ?? 'application/octet-stream';
}
const formatBytes = (bytes?: number) => bytes == null ? 'Size unavailable' : bytes < 1024 * 1024 ? `${(bytes / 1024).toFixed(1)} KB` : `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
const formatDuration = (seconds?: number) => seconds == null ? 'Duration pending' : `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`;
const agentScopes = ['media:read', 'media:write', 'jobs:read', 'jobs:write', 'exports:read', 'webhooks:write', 'settings:read', 'settings:write'];
const terminal = ['completed', 'partially_completed', 'failed', 'cancelled'];
const downloadFiles: Array<{ artifact: string; label: string; field: keyof Job }> = [
  { artifact: 'transcript', label: 'Transcript (.txt)', field: 'transcript_text_object' },
  { artifact: 'transcript-json', label: 'Transcript (.json)', field: 'transcript_json_object' },
  { artifact: 'analysis', label: 'Summary (.json)', field: 'analysis_object' },
  { artifact: 'analysis-markdown', label: 'Summary (.md)', field: 'analysis_markdown_object' },
];

function DownloadMenu({ job, onDownload }: { job: Job; onDownload: (jobId: string, artifact: string) => void }) {
  return <details className="download-menu"><summary className="secondary" aria-label="Download files" title="Download files"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v12m0 0 5-5m-5 5-5-5M5 18v3h14v-3" /></svg></summary><div className="download-menu-popover">{downloadFiles.map((entry) => <button type="button" key={entry.artifact} disabled={!job[entry.field]} onClick={() => onDownload(job.job_id, entry.artifact)}>{entry.label}</button>)}</div></details>;
}

export default function App() {
  const [user, setUser] = useState<User | null>(null);
  const [authReady, setAuthReady] = useState(false);
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [authError, setAuthError] = useState('');
  const [authNotice, setAuthNotice] = useState('');
  const [resetBusy, setResetBusy] = useState(false);
  const [file, setFile] = useState<File | null>(null);
  const [job, setJob] = useState<Job | null>(null);
  const [message, setMessage] = useState('Choose an audio or video file to begin.');
  const [busy, setBusy] = useState(false);
  const [cancellingJobIds, setCancellingJobIds] = useState<string[]>([]);
  const [uploadProgress, setUploadProgress] = useState(0);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [transcriptionPrompt, setTranscriptionPrompt] = useState('');
  const [summaryPrompt, setSummaryPrompt] = useState('');
  const [history, setHistory] = useState<Job[]>([]);
  const [settingsMessage, setSettingsMessage] = useState('');
  const [agentKeys, setAgentKeys] = useState<AgentCredential[]>([]);
  const [agentName, setAgentName] = useState('My AI agent');
  const [selectedScopes, setSelectedScopes] = useState<string[]>(['media:read', 'jobs:read']);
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
    event.preventDefault(); setAuthError(''); setAuthNotice('');
    try {
      await setPersistence(auth, browserLocalPersistence);
      await signInWithEmailAndPassword(auth, email, password);
    } catch (error) { setAuthError(error instanceof Error ? error.message : 'Authentication failed.'); }
  }

  async function resetPassword() {
    setAuthError(''); setAuthNotice('');
    if (!email.trim()) { setAuthError('Enter the email for this account.'); return; }
    setResetBusy(true);
    try {
      await sendPasswordResetEmail(auth, email.trim());
    } catch {
      // Do not reveal whether the email is registered.
    } finally {
      setResetBusy(false);
      setAuthNotice('If an account exists for that email, a password reset message has been sent.');
    }
  }

  useEffect(() => {
    if (!user) return;
    let active = true;
    void user.getIdToken().then(async (token) => {
      const [keyData, prefs, jobs] = await Promise.all([apiRequest<{ keys: AgentCredential[] }>('/agent-keys', token), apiRequest<{ transcription_prompt: string; summary_prompt: string; default_summary_prompt: string }>('/settings', token), apiRequest<{ jobs: Job[] }>('/jobs', token)]);
      if (active) { setAgentKeys(keyData.keys); setTranscriptionPrompt(prefs.transcription_prompt); setSummaryPrompt(prefs.summary_prompt); setHistory(jobs.jobs); }
    }).catch((error) => { if (active) setAgentError(error instanceof Error ? error.message : 'Could not load account data.'); });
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

  async function saveSettings(event: FormEvent) {
    event.preventDefault(); if (!user) return;
    try { await apiRequest('/settings', await user.getIdToken(), { method: 'PUT', body: JSON.stringify({ transcription_prompt: transcriptionPrompt, summary_prompt: summaryPrompt }) }); setSettingsMessage('Saved. Prompts apply to new jobs.'); }
    catch (error) { setSettingsMessage(error instanceof Error ? error.message : 'Could not save settings.'); }
  }

  async function start() {
    if (!user || !file) return;
    setBusy(true); setUploadProgress(0); setMessage('Preparing secure upload…'); setJob(null);
    try {
      const idToken = await user.getIdToken();
      const session = await apiRequest<UploadSession>('/media/uploads', idToken, { method: 'POST', body: JSON.stringify({ filename: file.name, content_type: getUploadContentType(file), size_bytes: file.size }) });
      await uploadToSignedUrl(session.upload_url, file, session.headers, setUploadProgress);
      const media = await apiRequest<Media>(`/media/uploads/${session.session_id}/confirm`, idToken, { method: 'POST' });
      const created = await apiRequest<Job>('/jobs', idToken, { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() }, body: JSON.stringify({ media_id: media.media_id, job_type: 'transcription_analysis' }) });
      setJob({ ...created, media_id: media.media_id, filename: file.name, size_bytes: file.size }); setMessage('Upload complete. Your job is queued.');
      setHistory((items) => [{ ...created, filename: file.name, size_bytes: file.size }, ...items]);
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Request failed.'); }
    finally { setBusy(false); }
  }

  useEffect(() => {
    if (!user || !job || terminal.includes(job.status)) return;
    let active = true;
    const timer = window.setInterval(async () => {
      try { const updated = await apiRequest<Job>(`/jobs/${job.job_id}`, await user.getIdToken()); if (active) { setJob((current) => current?.job_id === updated.job_id ? { ...updated, media_id: current.media_id } : current); setHistory((items) => items.map((item) => item.job_id === updated.job_id ? { ...item, ...updated, media_id: item.media_id } : item)); } }
      catch { /* keep polling through transient network failures */ }
    }, 3000);
    return () => { active = false; window.clearInterval(timer); };
  }, [user, job?.job_id, job?.status]);

  async function downloadArtifact(jobId: string, artifact: string) {
    if (!user) return;
    try {
      const result = await apiRequest<{ download_url: string }>(`/jobs/${jobId}/artifacts/${artifact}`, await user.getIdToken());
      const link = document.createElement('a');
      link.href = result.download_url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      link.click();
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Could not prepare download.'); }
  }

  async function cancelJob(jobId: string) {
    if (!user || cancellingJobIds.includes(jobId)) return;
    setCancellingJobIds((ids) => [...ids, jobId]);
    try {
      const updated = await apiRequest<Job>(`/jobs/${jobId}/cancel`, await user.getIdToken(), { method: 'POST' });
      setJob((current) => current?.job_id === jobId ? { ...current, ...updated } : current);
      setHistory((items) => items.map((item) => item.job_id === jobId ? { ...item, ...updated } : item));
      setMessage(`Cancellation requested for ${updated.filename ?? 'job'}.`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : 'Could not cancel job.');
    } finally {
      setCancellingJobIds((ids) => ids.filter((id) => id !== jobId));
    }
  }

  async function retryJob() {
    if (!user || !job?.media_id) return;
    setBusy(true); setMessage('Retrying with a new job…');
    try { const created = await apiRequest<Job>('/jobs', await user.getIdToken(), { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() }, body: JSON.stringify({ media_id: job.media_id, job_type: 'transcription_analysis' }) }); setJob({ ...created, media_id: job.media_id }); }
    catch (error) { setMessage(error instanceof Error ? error.message : 'Could not retry job.'); }
    finally { setBusy(false); }
  }

  if (!authReady) return <main className="shell"><p role="status">Restoring your secure session…</p></main>;
  if (!user) return <main className="shell auth-shell"><section className="card"><p className="eyebrow">AMVO AI</p><h1>Private media intelligence.</h1><form onSubmit={authenticate} className="auth-form"><label>Email<input type="email" autoComplete="email" required value={email} onChange={(event) => setEmail(event.target.value)} /></label><label>Password<input type="password" autoComplete="current-password" minLength={6} required value={password} onChange={(event) => setPassword(event.target.value)} /></label><button type="submit">Sign in</button></form><button type="button" className="link-button" disabled={resetBusy} onClick={() => void resetPassword()}>{resetBusy ? 'Sending reset email…' : 'Forgot password?'}</button>{authNotice && <p className="hint" role="status">{authNotice}</p>}{authError && <p className="error" role="alert">{authError}</p>}</section></main>;

  return <main className="shell"><header className="topbar"><div><p className="eyebrow">AMVO AI / workspace</p><h1>Transcribe and understand.</h1><p className="muted">Signed in as {user.email ?? user.uid}</p></div><div><button className="secondary" onClick={() => setSettingsOpen(!settingsOpen)}>{settingsOpen ? 'Close settings' : 'Settings'}</button> <button className="secondary" onClick={() => void signOut(auth)}>Sign out</button></div></header>{settingsOpen && <><section className="card"><h2>Personal prompts</h2><p className="muted">Leave either prompt blank to use its built-in default. Changes apply to new jobs.</p><form className="key-form" onSubmit={(event) => void saveSettings(event)}><label>Transcription prompt<textarea rows={5} value={transcriptionPrompt} onChange={(event) => setTranscriptionPrompt(event.target.value)} /></label><label>Summary prompt<textarea rows={8} value={summaryPrompt} onChange={(event) => setSummaryPrompt(event.target.value)} /></label><button>Save prompts</button><p role="status">{settingsMessage}</p></form></section><section className="card"><h2>API management</h2><form className="key-form" onSubmit={(event) => { event.preventDefault(); void createAgentKey(); }}><label>Key name<input required maxLength={80} value={agentName} onChange={(event) => setAgentName(event.target.value)} /></label><fieldset><legend>Permissions</legend><div className="scope-grid">{agentScopes.map((scope) => <label key={scope}><input type="checkbox" checked={selectedScopes.includes(scope)} onChange={(event) => setSelectedScopes((current) => event.target.checked ? [...current, scope] : current.filter((item) => item !== scope))} />{scope}</label>)}</div></fieldset><button disabled={agentBusy || selectedScopes.length === 0}>{agentBusy ? 'Working…' : 'Generate API key'}</button></form>{newAgentKey && <div className="key-reveal" role="status"><strong>Copy this key now — it cannot be viewed again.</strong><div className="key-copy"><code>{newAgentKey}</code><button type="button" className="secondary" onClick={() => void navigator.clipboard.writeText(newAgentKey)}>Copy key</button></div></div>}{agentError && <p className="error" role="alert">{agentError}</p>}{agentKeys.length > 0 && <div className="key-list">{agentKeys.map((key) => <div className="key-item" key={key.key_id}><div><strong>{key.name}</strong><p className="hint">amvo_agent_…{key.key_hint} · {key.scopes.join(', ')}</p><span className={key.revoked_at ? 'error' : 'status'}>{key.revoked_at ? 'Revoked' : 'Active'}</span>{key.last_used_at && <span className="hint"> · Last used {new Date(key.last_used_at).toLocaleString()}</span>}</div><button className="secondary" disabled={busy || !!key.revoked_at} onClick={() => void revokeAgentKey(key.key_id)}>Revoke</button></div>)}</div>}</section></>}<section className="card"><h2>New analysis</h2><label className="drop" htmlFor="media-file"><span>{file ? file.name : 'Choose audio or video'}</span><input id="media-file" ref={fileInput} type="file" accept={filePickerAccept} onChange={(event) => setFile(event.target.files?.[0] ?? null)} /></label><button disabled={!file || busy} onClick={start}>{busy ? 'Working…' : 'Start analysis'}</button>{busy && uploadProgress > 0 && <div className="upload-state"><div className="row"><span>Uploading</span><span>{uploadProgress}%</span></div><progress aria-label="Upload progress" max="100" value={uploadProgress} /></div>}<p className="message" role="status">{message}</p></section>{job && <section className="card" aria-live="polite"><div className="row"><h2>Job status</h2><strong className="status">{job.status.replace(/_/g, ' ')}</strong></div><div className="job-status-details"><div><p className="muted">{job.filename ?? 'File'} · {formatBytes(job.size_bytes)} · {formatDuration(job.duration_seconds)}</p><p className="muted">{job.step.replace(/_/g, ' ')} · {job.progress}%</p></div><DownloadMenu job={job} onDownload={(jobId, artifact) => void downloadArtifact(jobId, artifact)} /></div>{job.transcript_quality_warnings && job.transcript_quality_warnings.length > 0 && <aside className="quality-check" aria-label="Transcript quality checks"><strong>Transcript quality check</strong><p>Automated local heuristics only — please review the transcript.</p><ul>{job.transcript_quality_warnings.map((warning, index) => <li key={`${warning.code}-${index}`}>{warning.segment ? <strong>Segment {warning.segment}: </strong> : null}{warning.message}</li>)}</ul></aside>}{!terminal.includes(job.status) && <button className="secondary" disabled={busy} onClick={() => void cancelJob(job.job_id)}>{cancellingJobIds.includes(job.job_id) ? 'Cancelling…' : 'Cancel job'}</button>}{job.error_message && <div className="notice"><p className="error">{job.error_message}</p>{job.media_id && <button disabled={busy} onClick={retryJob}>Retry analysis</button>}</div>}</section>}{history.length > 0 && <section className="card"><h2>History</h2><div className="key-list">{history.map((item) => <div className="job-card-details" key={item.job_id}><div><strong>{item.status.replace(/_/g, ' ')}</strong><p className="hint">{item.filename ?? 'File'} · {formatBytes(item.size_bytes)} · {formatDuration(item.duration_seconds)} · {item.created_at ? new Date(item.created_at).toLocaleString() : 'Recent'}</p></div><span className="muted">{item.progress}%</span>{!terminal.includes(item.status) && <button type="button" className="secondary icon-button" aria-label={`Cancel ${item.filename ?? 'running job'}`} title="Cancel job" disabled={cancellingJobIds.includes(item.job_id)} onClick={() => void cancelJob(item.job_id)}><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18" /></svg></button>}<DownloadMenu job={item} onDownload={(jobId, artifact) => void downloadArtifact(jobId, artifact)} /></div>)}</div><p className="hint">Jobs and related files are kept for seven days.</p></section>}</main>;
}
