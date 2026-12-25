import { FormEvent, useEffect, useRef, useState } from 'react';
import { browserLocalPersistence, createUserWithEmailAndPassword, onAuthStateChanged, setPersistence, signInWithEmailAndPassword, signOut, User } from 'firebase/auth';
import { auth } from './firebase';
import { apiRequest, uploadToSignedUrl } from './api';
import './styles.css';

type Job = { job_id: string; media_id?: string; status: string; step: string; progress: number; error_message?: string | null; analysis_summary?: string | null };
type UploadSession = { session_id: string; upload_url: string; headers: { 'Content-Type': string } };
type Media = { media_id: string };
type Artifact = { download_url: string; expires_in_seconds: string };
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

  async function start() {
    if (!user || !file) return;
    setBusy(true); setUploadProgress(0); setMessage('Preparing secure upload…'); setJob(null); setArtifactUrls({}); setTranscript(''); setAnalysis(''); setResultsError('');
    try {
      const idToken = await user.getIdToken();
      const session = await apiRequest<UploadSession>('/media/uploads', idToken, { method: 'POST', body: JSON.stringify({ filename: file.name, content_type: file.type || 'application/octet-stream', size_bytes: file.size }) });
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
  if (!user) return <main className="shell auth-shell"><section className="card"><p className="eyebrow">AMVO AI</p><h1>Private media intelligence.</h1><p className="muted">Sign in to securely upload media and access your results.</p><form onSubmit={authenticate} className="auth-form"><label>Email<input type="email" autoComplete="email" required value={email} onChange={(event) => setEmail(event.target.value)} /></label><label>Password<input type="password" autoComplete={authMode === 'login' ? 'current-password' : 'new-password'} minLength={6} required value={password} onChange={(event) => setPassword(event.target.value)} /></label><button type="submit">{authMode === 'login' ? 'Sign in' : 'Create account'}</button></form><button className="link-button" onClick={() => { setAuthMode(authMode === 'login' ? 'register' : 'login'); setAuthError(''); }}>{authMode === 'login' ? 'New here? Create an account' : 'Already registered? Sign in'}</button>{authError && <p className="error" role="alert">{authError}</p>}<p className="hint">Email/password sign-in must be enabled in Firebase Authentication.</p></section></main>;

  return <main className="shell"><header className="topbar"><div><p className="eyebrow">AMVO AI / workspace</p><h1>Transcribe and understand.</h1><p className="muted">Signed in as {user.email ?? user.uid}</p></div><button className="secondary" onClick={() => void signOut(auth)}>Sign out</button></header><section className="card"><h2>New analysis</h2><label className="drop" htmlFor="media-file"><span>{file ? file.name : 'Choose audio or video'}</span><span className="hint">Supported files up to the configured upload limit</span><input id="media-file" ref={fileInput} type="file" accept="audio/*,video/*" onChange={(event) => setFile(event.target.files?.[0] ?? null)} /></label><button disabled={!file || busy} onClick={start}>{busy ? 'Working…' : 'Start analysis'}</button>{busy && uploadProgress > 0 && <div className="upload-state"><div className="row"><span>Uploading</span><span>{uploadProgress}%</span></div><progress aria-label="Upload progress" max="100" value={uploadProgress} /></div>}<p className="message" role="status">{message}</p></section>{job && <section className="card" aria-live="polite"><div className="row"><h2>Job status</h2><strong className="status">{job.status.replace(/_/g, ' ')}</strong></div><div className="progress" role="progressbar" aria-label="Job progress" aria-valuemin={0} aria-valuemax={100} aria-valuenow={job.progress}><i style={{ width: `${job.progress}%` }} /></div><p className="muted">{job.step.replace(/_/g, ' ')} · {job.progress}%</p>{!terminal.includes(job.status) && <button className="secondary" disabled={busy} onClick={cancelJob}>Cancel job</button>}{job.analysis_summary && <p>{job.analysis_summary}</p>}{job.error_message && <div className="notice"><p className="error">{job.error_message}</p><p className="hint">This job stopped. You can retry using the already uploaded media.</p>{job.media_id && <button disabled={busy} onClick={retryJob}>Retry analysis</button>}</div>}{resultsError && <p className="error" role="alert">{resultsError}</p>}{Object.entries({ transcript: 'Transcript text', 'transcript-json': 'Transcript JSON', analysis: 'Analysis JSON', 'analysis-markdown': 'Analysis report' }).map(([key, label]) => artifactUrls[key] && <a className="download" key={key} href={artifactUrls[key]} target="_blank" rel="noreferrer">Download {label}</a>)}{transcript && <article className="result"><h3>Transcript</h3><pre>{transcript}</pre></article>}{analysis && <article className="result"><h3>Analysis</h3><pre>{analysis}</pre></article>}</section>}</main>;
}
