// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import '@testing-library/jest-dom/vitest';
import { LoginPage, friendlyAuthError } from './LoginPage';

const { apiStubs, loginMock } = vi.hoisted(() => ({
  apiStubs: {
    csrf: vi.fn(),
    me: vi.fn(),
    forgotPassword: vi.fn(),
    verifyResetOtp: vi.fn(),
    resetPassword: vi.fn(),
  },
  loginMock: vi.fn(),
}));

vi.mock('../../api/client', () => ({
  api: apiStubs,
}));

vi.mock('../../stores/auth', () => ({
  useAuth: () => ({ login: loginMock, user: null, loading: false }),
}));

function renderPage(initialEntries: string[] = ['/login']) {
  return render(
    <MemoryRouter initialEntries={initialEntries}>
      <LoginPage />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  cleanup();
  apiStubs.csrf.mockReset();
  apiStubs.me.mockReset();
  apiStubs.forgotPassword.mockReset();
  apiStubs.verifyResetOtp.mockReset();
  apiStubs.resetPassword.mockReset();
  loginMock.mockReset();
  vi.useRealTimers();
});

describe('LoginPage forgot/OTP/reset flow', () => {
  it('completes Forgot Password -> OTP verification -> Reset Password with resend countdown', async () => {
    const user = userEvent.setup();
    apiStubs.forgotPassword.mockResolvedValue({
      message: 'If the email is registered, a 6-digit verification code has been sent.',
      resend_after_seconds: 60,
    });
    apiStubs.verifyResetOtp.mockResolvedValue({
      verified: true,
      reset_token: 'rst_tok_once',
      message: 'Verification code confirmed.',
    });
    apiStubs.resetPassword.mockResolvedValue({
      message: 'Password has been reset successfully.',
    });

    renderPage();
    await user.click(screen.getByRole('button', { name: /Forgot password/ }));
    await user.type(screen.getByLabelText('Email'), 'faculty@example.edu');
    await user.click(screen.getByRole('button', { name: /Send verification code/ }));

    await waitFor(() => expect(apiStubs.forgotPassword).toHaveBeenCalledWith('faculty@example.edu'));
    await screen.findByText(/If the email is registered/);
    const resendBtn = screen.getByRole('button', { name: /Resend code in 60s/ });
    expect(resendBtn).toBeDisabled();

    await user.type(screen.getByLabelText('Verification code'), '123456');
    await user.click(screen.getByRole('button', { name: /Verify code/ }));
    await waitFor(() => expect(apiStubs.verifyResetOtp).toHaveBeenCalledWith('faculty@example.edu', '123456'));

    await screen.findByText('Reset Password');
    await user.type(screen.getByLabelText('New password'), 'brand-new-9');
    await user.type(screen.getByLabelText('Confirm password'), 'brand-new-9');
    await user.click(screen.getByRole('button', { name: /^Reset password$/ }));

    await waitFor(() => expect(apiStubs.resetPassword).toHaveBeenCalledWith('faculty@example.edu', 'rst_tok_once', 'brand-new-9'));
    await screen.findByText(/Password has been reset successfully/);
  });

  it('enables Resend code after countdown expires', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    apiStubs.forgotPassword.mockResolvedValue({
      message: 'If the email is registered, a 6-digit verification code has been sent.',
      resend_after_seconds: 2,
    });

    renderPage();
    await user.click(screen.getByRole('button', { name: /Forgot password/ }));
    await user.type(screen.getByLabelText('Email'), 'faculty@example.edu');
    await user.click(screen.getByRole('button', { name: /Send verification code/ }));

    await screen.findByRole('button', { name: /Resend code in 2s/ });
    expect(screen.getByRole('button', { name: /Resend code in 2s/ })).toBeDisabled();

    await act(async () => {
      vi.advanceTimersByTime(2200);
    });

    const resendEnabled = screen.getByRole('button', { name: /^Resend code$/ });
    expect(resendEnabled).toBeEnabled();
    await user.click(resendEnabled);
    await waitFor(() => expect(apiStubs.forgotPassword).toHaveBeenCalledTimes(2));
  });

  it('shows honest 503 unavailable error without faking OTP success', async () => {
    const user = userEvent.setup();
    apiStubs.forgotPassword.mockRejectedValue(
      new Error('{"error":"EMAIL_UNAVAILABLE","message":"Password reset email is currently unavailable. Please contact the administrator."}'),
    );
    renderPage();
    await user.click(screen.getByRole('button', { name: /Forgot password/ }));
    await user.type(screen.getByLabelText('Email'), 'faculty@example.edu');
    await user.click(screen.getByRole('button', { name: /Send verification code/ }));
    await screen.findByText(/Password reset email is currently unavailable/);
    expect(screen.queryByLabelText('Verification code')).toBeNull();
    expect(screen.queryByText(/EMAIL_UNAVAILABLE/)).toBeNull();
  });

  it('validates 6-digit OTP format and password confirmation client-side', async () => {
    const user = userEvent.setup();
    apiStubs.forgotPassword.mockResolvedValue({ message: 'Sent', resend_after_seconds: 60 });
    apiStubs.verifyResetOtp.mockResolvedValue({ verified: true, reset_token: 'rst_1', message: 'OK' });

    renderPage();
    await user.click(screen.getByRole('button', { name: /Forgot password/ }));
    await user.type(screen.getByLabelText('Email'), 'faculty@example.edu');
    await user.click(screen.getByRole('button', { name: /Send verification code/ }));

    await user.type(screen.getByLabelText('Verification code'), '12ab');
    await user.click(screen.getByRole('button', { name: /Verify code/ }));
    await screen.findByText(/Verification code must be 6 digits/);
    expect(apiStubs.verifyResetOtp).not.toHaveBeenCalled();

    await user.clear(screen.getByLabelText('Verification code'));
    await user.type(screen.getByLabelText('Verification code'), '654321');
    await user.click(screen.getByRole('button', { name: /Verify code/ }));
    await screen.findByText('Reset Password');

    await user.type(screen.getByLabelText('New password'), 'brand-new-9');
    await user.type(screen.getByLabelText('Confirm password'), 'different-9');
    await user.click(screen.getByRole('button', { name: /^Reset password$/ }));
    await screen.findByText(/Passwords do not match/);
    expect(apiStubs.resetPassword).not.toHaveBeenCalled();
  });

  it('/reset opens Forgot Password directly in OTP flow', async () => {
    renderPage(['/reset']);
    expect(await screen.findByText('Forgot Password')).toBeInTheDocument();
  });
});

describe('friendlyAuthError (no raw JSON in UI)', () => {
  it('maps invalid/expired OTP errors cleanly', () => {
    expect(friendlyAuthError(
      new Error('{"error":"AUTHENTICATION_ERROR","message":"Invalid or expired verification code","details":{}}'),
      'fallback',
    )).toMatch(/verification code is invalid or has expired/);
  });

  it('maps rate limiting and cooldown messages cleanly', () => {
    expect(friendlyAuthError(
      new Error('{"error":"RATE_LIMIT_EXCEEDED","message":"Please wait 60 seconds before requesting another verification code."}'),
      'fallback',
    )).toMatch(/Please wait 60 seconds/);
  });

  it('maps EMAIL_UNAVAILABLE and FastAPI validation envelopes cleanly', () => {
    expect(friendlyAuthError(
      new Error('{"error":"EMAIL_UNAVAILABLE","message":"Password reset email is currently unavailable. Please contact the administrator."}'),
      'fallback',
    )).toBe('Password reset email is currently unavailable. Please contact the administrator.');
    expect(friendlyAuthError(
      new Error('{"detail":[{"type":"value_error","loc":["body","email"],"msg":"value is not a valid email address"}]}'),
      'fallback',
    )).toBe('Please enter a valid email address.');
  });
});
