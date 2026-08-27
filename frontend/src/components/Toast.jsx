import { AlertCircle, CheckCircle2, X } from 'lucide-react';

export default function Toast({ toast, dismiss }) {
  if (!toast) return null;
  const Icon = toast.error ? AlertCircle : CheckCircle2;
  return <div className={`toast ${toast.error ? 'error' : ''}`} role="status" aria-live="polite">
    <Icon /><span>{toast.message}</span><button onClick={dismiss} aria-label="Dismiss"><X /></button>
  </div>;
}
