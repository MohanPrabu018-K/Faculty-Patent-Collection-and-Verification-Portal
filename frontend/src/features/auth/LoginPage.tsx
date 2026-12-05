import { useEffect, useState } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { useForm } from 'react-hook-form';
import { z } from 'zod';
import { zodResolver } from '@hookform/resolvers/zod';
import { useAuth } from '../../stores/auth';
import { api } from '../../api/client';

const schema = z.object({ email: z.string().email(), password: z.string().min(6) });
type FormData = z.infer<typeof schema>;

const forgotSchema = z.object({ email: z.string().email() });
type ForgotFormData = z.infer<typeof forgotSchema>;

const otpSchema = z.object({
  otp: z.string().trim().regex(/^\d{6}$/, 'Verification code must be 6 digits'),
});
type OtpFormData = z.infer<typeof otpSchema>;

const resetSchema = z.object({
  newPassword: z.string().min(6, 'Password must be at least 6 characters'),
  confirmPassword: z.string().min(6, 'Password must be at least 6 characters'),
}).refine((d) => d.newPassword === d.confirmPassword, {
  message: 'Passwords do not match',
  path: ['confirmPassword'],
});
type ResetFormData = z.infer<typeof resetSchema>;

/** Role home pages. Invalid credentials / expired sessions always land here first. */
function homeForRole(role: string): string {
  if (role === 'super_admin') return '/admin/dashboard';
  if (role === 'hod_admin') return '/hod/dashboard';
  return '/faculty/dashboard';
}

/** Only honor a saved `from` location when the role is allowed to see it. */
function allowedFrom(from: unknown, role: string): string | null {
  if (typeof from !== 'string' || !from.startsWith('/')) return null;
  if (from.startsWith('/admin/')) return role === 'super_admin' ? from : null;
  if (from.startsWith('/hod/')) return role === 'hod_admin' || role === 'super_admin' ? from : null;
  return from;
}

type View = 'login' | 'forgot' | 'verify_otp' | 'reset';

/** Shown when /reset is opened directly without completing OTP verification. */
export const MISSING_RESET_OTP_MESSAGE =
  'Please request and verify a 6-digit verification code first to reset your password.';

/**
 * Map login/forgot/OTP/reset failures to clean user-facing text.
 */
export function friendlyAuthError(err: unknown, fallback: string): string {
  if (err instanceof Error) {
    const text = err.message.trim();
    if (text.startsWith('{') || text.startsWith('[')) {
      try {
        const parsed: unknown = JSON.parse(text);
        const message =
          parsed && typeof parsed === 'object' && typeof (parsed as Record<string, unknown>).message === 'string'
            ? String((parsed as Record<string, unknown>).message)
            : null;
        if (message) {
          if (/invalid or expired (verification code|reset token)/i.test(message)) {
            return 'Your verification code is invalid or has expired. Please request a new code.';
          }
          if (/too many attempts|please wait/i.test(message)) {
            return message;
          }
          if (/password reset email is currently unavailable|email_unavailable/i.test(message)) {
            return 'Password reset email is currently unavailable. Please contact the administrator.';
          }
          return message;
        }
        const detail = parsed && typeof parsed === 'object'
          ? (parsed as Record<string, unknown>).detail
          : null;
        if (Array.isArray(detail) && detail.length > 0) {
          const first = detail[0] as Record<string, unknown>;
          const msg = typeof first?.msg === 'string' ? first.msg : null;
          if (msg && /valid email address/i.test(msg)) {
            return 'Please enter a valid email address.';
          }
          if (msg) return `Invalid request: ${msg}`;
        }
      } catch {
        /* fall through to generic */
      }
      return fallback;
    }
    return err.message;
  }
  return fallback;
}

export function LoginPage() {
  const { login } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const [error, setError] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [view, setView] = useState<View>(location.pathname === '/reset' ? 'forgot' : 'login');
  const [resetEmail, setResetEmail] = useState('');
  const [resetToken, setResetToken] = useState('');
  const [resendCooldown, setResendCooldown] = useState(0);
  const [resendingOtp, setResendingOtp] = useState(false);
  const [forgotSuccess, setForgotSuccess] = useState('');
  const [resetSuccess, setResetSuccess] = useState('');
  const { register, handleSubmit, formState: { errors, isSubmitting } } = useForm<FormData>({ resolver: zodResolver(schema) });
  const { register: registerForgot, handleSubmit: handleForgotSubmit, formState: { errors: forgotErrors, isSubmitting: forgotSubmitting } } = useForm<ForgotFormData>({ resolver: zodResolver(forgotSchema) });
  const { register: registerOtp, handleSubmit: handleOtpSubmit, reset: resetOtpForm, formState: { errors: otpErrors, isSubmitting: otpSubmitting } } = useForm<OtpFormData>({ resolver: zodResolver(otpSchema) });
  const { register: registerReset, handleSubmit: handleResetSubmit, reset: resetPasswordForm, formState: { errors: resetErrors, isSubmitting: resetSubmitting } } = useForm<ResetFormData>({ resolver: zodResolver(resetSchema) });

  useEffect(() => {
    if (resendCooldown <= 0) return;
    const timer = window.setInterval(() => {
      setResendCooldown((prev) => (prev <= 1 ? 0 : prev - 1));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [resendCooldown]);

  const clearRecoveryState = () => {
    setError('');
    setForgotSuccess('');
    setResetEmail('');
    setResetToken('');
    setResendCooldown(0);
    resetOtpForm();
    resetPasswordForm();
  };

  const onSubmit = async (data: FormData) => {
    setError('');
    try {
      const csrf = await api.csrf();
      const me = await login(data.email, data.password, csrf.csrf_token);
      const from = (location.state as { from?: unknown } | null)?.from;
      navigate(allowedFrom(from, me.role) ?? homeForRole(me.role), { replace: true });
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Login failed';
      if (message.includes('Invalid email or password')) {
        setError('Invalid email or password. Please try again.');
      } else if (message.includes('Account is deactivated')) {
        setError('Your account has been deactivated. Please contact an administrator.');
      } else {
        setError(friendlyAuthError(err, 'Login failed. Please try again.'));
      }
    }
  };

  const onForgotSubmit = async (data: ForgotFormData) => {
    setError('');
    setForgotSuccess('');
    try {
      const normalized = data.email.trim();
      const result = await api.forgotPassword(normalized);
      setResetEmail(normalized);
      setResetToken('');
      resetOtpForm();
      setForgotSuccess(result.message || 'If the email is registered, a 6-digit verification code has been sent.');
      setResendCooldown(result.resend_after_seconds ?? 60);
      setView('verify_otp');
    } catch (err) {
      setError(friendlyAuthError(err, 'Failed to send verification code. Please try again later.'));
    }
  };

  const onOtpSubmit = async (data: OtpFormData) => {
    setError('');
    if (!resetEmail) {
      setView('forgot');
      setError(MISSING_RESET_OTP_MESSAGE);
      return;
    }
    try {
      const result = await api.verifyResetOtp(resetEmail, data.otp.trim());
      setResetToken(result.reset_token);
      setView('reset');
    } catch (err) {
      setError(friendlyAuthError(err, 'Your verification code is invalid or has expired. Please request a new code.'));
    }
  };

  const onResendOtp = async () => {
    if (!resetEmail || resendCooldown > 0 || resendingOtp) return;
    setError('');
    setResendingOtp(true);
    try {
      const result = await api.forgotPassword(resetEmail);
      setForgotSuccess(result.message || 'If the email is registered, a 6-digit verification code has been sent.');
      setResendCooldown(result.resend_after_seconds ?? 60);
      resetOtpForm();
    } catch (err) {
      setError(friendlyAuthError(err, 'Failed to resend verification code. Please try again later.'));
    } finally {
      setResendingOtp(false);
    }
  };

  const onResetSubmit = async (data: ResetFormData) => {
    setError('');
    setResetSuccess('');
    if (!resetEmail || !resetToken) {
      setError(MISSING_RESET_OTP_MESSAGE);
      setView('forgot');
      return;
    }
    try {
      const result = await api.resetPassword(resetEmail, resetToken, data.newPassword);
      setResetSuccess(result.message || 'Password reset successfully. You can now log in.');
      setResetEmail('');
      setResetToken('');
      setResendCooldown(0);
      resetOtpForm();
      resetPasswordForm();
      setView('login');
    } catch (err) {
      setError(friendlyAuthError(err, 'Password reset failed. Please request a new verification code.'));
    }
  };

  return (
    <div className="auth-page">
      <div className="auth-card">
        <div className="eyebrow">Faculty Profile Portal</div>
        {view === 'login' && (
          <>
            <h1>Faculty login</h1>
            <p>Sign in to manage patent and design registrations.</p>
            <form onSubmit={handleSubmit(onSubmit)} className="stack">
              <div className="field">
                <label htmlFor="email">Email</label>
                <input {...register('email')} id="email" type="email" placeholder="faculty@example.edu" aria-label="Email" />
                {errors.email && <small className="field-error">{errors.email.message}</small>}
              </div>
              <div className="field">
                <label htmlFor="password">Password</label>
                <div className="password-row">
                  <input {...register('password')} id="password" type={showPassword ? 'text' : 'password'} placeholder="Enter password" aria-label="Password" />
                  <button type="button" className="btn btn-secondary" onClick={() => setShowPassword(v => !v)}>
                    {showPassword ? 'Hide' : 'Show'}
                  </button>
                </div>
                {errors.password && <small className="field-error">{errors.password.message}</small>}
              </div>
              {error && <div className="alert alert-error" role="alert" aria-live="polite">{error}</div>}
              {resetSuccess && <div className="alert alert-success" role="status">{resetSuccess}</div>}
              <button className="btn btn-primary" disabled={isSubmitting}>{isSubmitting ? 'Signing in...' : 'Login'}</button>
              <button type="button" className="btn btn-ghost" onClick={() => { clearRecoveryState(); setResetSuccess(''); setView('forgot'); }}>
                Forgot password?
              </button>
            </form>
          </>
        )}
        {view === 'forgot' && (
          <>
            <h1>Forgot Password</h1>
            <p>Enter your registered email address and we&apos;ll send you a 6-digit verification code.</p>
            <form onSubmit={handleForgotSubmit(onForgotSubmit)} className="stack">
              <div className="field">
                <label htmlFor="forgot-email">Email</label>
                <input {...registerForgot('email')} id="forgot-email" type="email" placeholder="faculty@example.edu" aria-label="Email" />
                {forgotErrors.email && <small className="field-error">{forgotErrors.email.message}</small>}
              </div>
              {error && <div className="alert alert-error" role="alert" aria-live="polite">{error}</div>}
              <button className="btn btn-primary" disabled={forgotSubmitting}>{forgotSubmitting ? 'Sending...' : 'Send verification code'}</button>
              <button type="button" className="btn btn-ghost" onClick={() => { clearRecoveryState(); setView('login'); }}>
                Back to login
              </button>
            </form>
          </>
        )}
        {view === 'verify_otp' && (
          <>
            <h1>Verify Code</h1>
            <p>Enter the 6-digit verification code sent to <strong>{resetEmail}</strong> (expires in 5 minutes).</p>
            <form onSubmit={handleOtpSubmit(onOtpSubmit)} className="stack">
              {forgotSuccess && <div className="alert alert-success" role="status">{forgotSuccess}</div>}
              <div className="field">
                <label htmlFor="reset-otp">Verification code</label>
                <input
                  {...registerOtp('otp')}
                  id="reset-otp"
                  type="text"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  maxLength={6}
                  placeholder="Enter 6-digit code"
                  aria-label="Verification code"
                />
                {otpErrors.otp && <small className="field-error">{otpErrors.otp.message}</small>}
              </div>
              {error && <div className="alert alert-error" role="alert" aria-live="polite">{error}</div>}
              <button className="btn btn-primary" disabled={otpSubmitting}>{otpSubmitting ? 'Verifying...' : 'Verify code'}</button>
              <button
                type="button"
                className="btn btn-secondary"
                disabled={resendCooldown > 0 || resendingOtp}
                onClick={onResendOtp}
              >
                {resendingOtp
                  ? 'Resending...'
                  : resendCooldown > 0
                    ? `Resend code in ${resendCooldown}s`
                    : 'Resend code'}
              </button>
              <button type="button" className="btn btn-ghost" onClick={() => { setError(''); setForgotSuccess(''); setView('forgot'); }}>
                Change email
              </button>
              <button type="button" className="btn btn-ghost" onClick={() => { clearRecoveryState(); setView('login'); }}>
                Back to login
              </button>
            </form>
          </>
        )}
        {view === 'reset' && (
          <>
            <h1>Reset Password</h1>
            {resetEmail && resetToken ? (
              <>
                <p>Enter a new password for <strong>{resetEmail}</strong>.</p>
                <form onSubmit={handleResetSubmit(onResetSubmit)} className="stack">
                  <div className="field">
                    <label htmlFor="new-password">New Password</label>
                    <input {...registerReset('newPassword')} id="new-password" type={showPassword ? 'text' : 'password'} placeholder="Enter new password" aria-label="New password" />
                    {resetErrors.newPassword && <small className="field-error">{resetErrors.newPassword.message}</small>}
                  </div>
                  <div className="field">
                    <label htmlFor="confirm-password">Confirm Password</label>
                    <input {...registerReset('confirmPassword')} id="confirm-password" type={showPassword ? 'text' : 'password'} placeholder="Confirm new password" aria-label="Confirm password" />
                    {resetErrors.confirmPassword && <small className="field-error">{resetErrors.confirmPassword.message}</small>}
                  </div>
                  {error && <div className="alert alert-error" role="alert" aria-live="polite">{error}</div>}
                  {resetSuccess && <div className="alert alert-success" role="status">{resetSuccess}</div>}
                  <button className="btn btn-primary" disabled={resetSubmitting}>{resetSubmitting ? 'Resetting...' : 'Reset password'}</button>
                  <button type="button" className="btn btn-ghost" onClick={() => { clearRecoveryState(); setView('login'); }}>
                    Back to login
                  </button>
                </form>
              </>
            ) : (
              <>
                <div className="alert alert-error" role="alert">{MISSING_RESET_OTP_MESSAGE}</div>
                <div className="stack" style={{ marginTop: 12 }}>
                  <button type="button" className="btn btn-primary" onClick={() => { clearRecoveryState(); setView('forgot'); }}>
                    Request verification code
                  </button>
                  <button type="button" className="btn btn-ghost" onClick={() => { clearRecoveryState(); setView('login'); }}>
                    Back to login
                  </button>
                </div>
              </>
            )}
          </>
        )}
        <footer className="auth-card-footer" style={{ marginTop: '24px', paddingTop: '16px', borderTop: '1px solid var(--border)', textAlign: 'center', fontSize: '13px', color: 'var(--muted)' }}>
          <span>Institutional IP Governance &bull; </span>
          <Link to="/privacy-policy" className="link" style={{ fontSize: '13px' }}>
            Privacy Policy
          </Link>
        </footer>
      </div>
    </div>
  );
}
