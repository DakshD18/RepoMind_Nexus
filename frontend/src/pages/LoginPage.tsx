import React, { useState, useEffect } from 'react';
import { Box, Card, Typography, TextField, Button, Divider, Container } from '@mui/material';
import { GoogleLogin, type CredentialResponse } from '@react-oauth/google';
import toast from 'react-hot-toast';
import { useNavigate, useSearchParams } from 'react-router-dom';
import GitHubIcon from '@mui/icons-material/GitHub';
import ArrowForwardIcon from '@mui/icons-material/ArrowForward';
import ArrowBackIcon from '@mui/icons-material/ArrowBack';
import FlashOnIcon from '@mui/icons-material/FlashOn';
import AutoAwesomeIcon from '@mui/icons-material/AutoAwesome';
import { RepoMindLogo } from '../components/RepoMindLogo';
import { googleLogin, githubLogin, emailLogin, emailRegister, demoLogin, socialDevLogin } from '../services/api';
import { useAuth } from '../context/AuthContext';

export const LoginPage: React.FC = () => {
  const { login } = useAuth();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();

  const [isSignUp, setIsSignUp] = useState(false);
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [firstName, setFirstName] = useState('');
  const [lastName, setLastName] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const codeHandledRef = React.useRef<string | null>(null);

  // Handle GitHub OAuth Redirect Code if present in URL (?code=...)
  useEffect(() => {
    const code = searchParams.get('code');
    if (code && codeHandledRef.current !== code) {
      codeHandledRef.current = code;
      // Clean up code from URL so re-renders / reloads do not reuse the single-use code
      window.history.replaceState({}, document.title, window.location.pathname);
      handleGitHubCode(code);
    }
  }, [searchParams]);

  const handleGitHubCode = async (code: string) => {
    const toastId = toast.loading('Authenticating with GitHub...');
    try {
      const response = await githubLogin(code);
      login(response.tokens.access, response.tokens.refresh, response.user);
      toast.success(`Welcome back, ${response.user.first_name || 'Developer'}!`, { id: toastId });
      navigate('/dashboard');
    } catch (error: any) {
      const msg = error?.response?.data?.error || 'GitHub authentication failed.';
      toast.error(msg, { id: toastId });
    }
  };

  const handleGoogleSuccess = async (credentialResponse: CredentialResponse) => {
    if (!credentialResponse.credential) {
      toast.error('Google login failed. Please try again.');
      return;
    }

    const toastId = toast.loading('Signing you in with Google...');
    try {
      const response = await googleLogin(credentialResponse.credential);
      login(response.tokens.access, response.tokens.refresh, response.user);
      toast.success(`Welcome back, ${response.user.first_name || 'Developer'}!`, { id: toastId });
      navigate('/dashboard');
    } catch (error: any) {
      const msg = error?.response?.data?.error || 'Google authentication failed.';
      toast.error(msg, { id: toastId });
    }
  };

  const rawGoogleId = import.meta.env.VITE_GOOGLE_CLIENT_ID;
  const hasGoogleOAuth = Boolean(
    rawGoogleId &&
    rawGoogleId !== 'your-google-client-id' &&
    rawGoogleId !== 'your-google-client-id.apps.googleusercontent.com' &&
    !rawGoogleId.includes('your-google-client-id')
  );
  const rawGitHubId = import.meta.env.VITE_GITHUB_CLIENT_ID;
  const hasGitHubOAuth = Boolean(
    rawGitHubId &&
    rawGitHubId !== 'your-github-client-id' &&
    !rawGitHubId.includes('your-github-client-id')
  );

  const handleDemoLogin = async () => {
    setIsLoading(true);
    const toastId = toast.loading('Connecting with Demo Account...');
    try {
      const response = await demoLogin();
      login(response.tokens.access, response.tokens.refresh, response.user);
      toast.success(`Welcome back, ${response.user.first_name || 'Developer'}!`, { id: toastId });
      navigate('/dashboard');
    } catch (error: any) {
      const msg = error?.response?.data?.error || 'Demo login failed.';
      toast.error(msg, { id: toastId });
    } finally {
      setIsLoading(false);
    }
  };

  const handleSocialDevLogin = async (provider: 'google' | 'github') => {
    setIsLoading(true);
    const providerName = provider === 'google' ? 'Google' : 'GitHub';
    const toastId = toast.loading(`Connecting with ${providerName} (Dev Mode)...`);
    try {
      const response = await socialDevLogin(provider);
      login(response.tokens.access, response.tokens.refresh, response.user);
      toast.success(
        `Welcome back, ${response.user.first_name || 'Developer'} (${providerName} Dev Mode)!`,
        { id: toastId }
      );
      navigate('/dashboard');
    } catch (error: any) {
      const msg = error?.response?.data?.error || `${providerName} authentication failed.`;
      toast.error(msg, { id: toastId });
    } finally {
      setIsLoading(false);
    }
  };

  const handleGoogleError = () => {
    toast.error('Google login was cancelled or failed.');
  };

  const handleGitHubRedirect = () => {
    const clientId = import.meta.env.VITE_GITHUB_CLIENT_ID || '';
    if (!clientId || clientId === 'your-github-client-id') {
      toast.error('GitHub OAuth is not configured in local environment. Use Email or 1-Click Demo Account.');
      return;
    }
    const redirectUri = window.location.origin + '/login';
    const githubAuthUrl = `https://github.com/login/oauth/authorize?client_id=${clientId}&redirect_uri=${encodeURIComponent(redirectUri)}&scope=user:email`;
    window.location.href = githubAuthUrl;
  };

  const handleEmailSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!email || !password) {
      toast.error('Please enter email and password.');
      return;
    }

    setIsLoading(true);
    const toastId = toast.loading(isSignUp ? 'Creating account...' : 'Signing in...');

    try {
      let response;
      if (isSignUp) {
        response = await emailRegister(email, password, firstName, lastName);
      } else {
        response = await emailLogin(email, password);
      }

      login(response.tokens.access, response.tokens.refresh, response.user);
      toast.success(`Welcome, ${response.user.first_name || 'Developer'}!`, { id: toastId });
      navigate('/dashboard');
    } catch (error: any) {
      const msg = error?.response?.data?.error || (isSignUp ? 'Registration failed.' : 'Login failed.');
      toast.error(msg, { id: toastId });
    } finally {
      setIsLoading(false);
    }
  };

  return (
    <Box
      sx={{
        minHeight: '100vh',
        background: '#050507',
        color: '#e2e8f0',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        position: 'relative',
        overflow: 'hidden',
        py: 6,
      }}
    >
      {/* Background ambient lighting */}
      <Box
        sx={{
          position: 'absolute',
          top: '-20%',
          left: '38%',
          transform: 'translateX(-50%)',
          width: '720px',
          height: '720px',
          borderRadius: '50%',
          background: 'radial-gradient(circle, rgba(255, 210, 31, 0.08) 0%, rgba(245, 158, 11, 0.02) 45%, transparent 70%)',
          filter: 'blur(70px)',
          pointerEvents: 'none',
        }}
      />
      <Box
        sx={{
          position: 'absolute',
          bottom: '-22%',
          right: '12%',
          width: '620px',
          height: '620px',
          borderRadius: '50%',
          background: 'radial-gradient(circle, rgba(56, 189, 248, 0.07) 0%, rgba(56, 189, 248, 0.02) 45%, transparent 70%)',
          filter: 'blur(70px)',
          pointerEvents: 'none',
        }}
      />

      {/* Modern subtle cyber dot overlay */}
      <Box
        sx={{
          position: 'absolute',
          inset: 0,
          backgroundImage: `
            radial-gradient(rgba(255, 255, 255, 0.08) 1px, transparent 1px)
          `,
          backgroundSize: '32px 32px',
          pointerEvents: 'none',
          opacity: 0.5,
        }}
      />

      {/* Back to Home Link */}
      <Box
        onClick={() => navigate('/')}
        sx={{
          position: 'absolute',
          top: 28,
          left: 28,
          display: 'flex',
          alignItems: 'center',
          gap: 1,
          color: '#94a3b8',
          cursor: 'pointer',
          fontSize: '0.85rem',
          fontWeight: 600,
          transition: 'all 0.2s',
          '&:hover': { color: '#38bdf8', transform: 'translateX(-2px)' },
        }}
      >
        <ArrowBackIcon fontSize="small" />
        Back to Home
      </Box>

      {/* Login Card */}
      <Container maxWidth="xs" sx={{ position: 'relative', zIndex: 1 }}>
        <Card
          sx={{
            background: 'rgba(18, 18, 24, 0.75)',
            backdropFilter: 'blur(20px)',
            border: '1px solid rgba(255, 255, 255, 0.1)',
            borderRadius: '20px',
            p: { xs: 3.5, sm: 4.5 },
            boxShadow: '0 25px 80px rgba(0, 0, 0, 0.85), 0 0 35px rgba(255, 210, 31, 0.06)',
          }}
        >
          {/* Logo Header */}
          <Box sx={{ textAlign: 'center', mb: 3.5 }}>
            <Box sx={{ display: 'inline-flex', justifyContent: 'center', mb: 1.5 }}>
              <RepoMindLogo size={52} withBox={true} showText={false} />
            </Box>
            <Typography
              component="div"
              sx={{
                fontWeight: 900,
                fontSize: '1.6rem',
                letterSpacing: '-0.03em',
                display: 'flex',
                alignItems: 'baseline',
                justifyContent: 'center',
                mb: 0.5,
              }}
            >
              <span style={{ color: '#ffffff' }}>Repo</span>
              <span style={{ color: '#FFD21F' }}>Mind</span>
              <Box
                component="span"
                sx={{
                  width: 6,
                  height: 6,
                  borderRadius: '50%',
                  background: '#FFD21F',
                  boxShadow: '0 0 8px #FFD21F',
                  display: 'inline-block',
                  ml: 0.6,
                }}
              />
            </Typography>
            <Typography sx={{ color: '#94a3b8', fontSize: '0.85rem' }}>
              {isSignUp ? 'Create your account to start analysing repos with AI' : 'Sign in to continue to RepoMind'}
            </Typography>
          </Box>

          {/* Quick Demo Access Banner */}
          <Box
            sx={{
              p: 2,
              mb: 3,
              borderRadius: '12px',
              background: 'rgba(255, 210, 31, 0.08)',
              border: '1px solid rgba(255, 210, 31, 0.35)',
              display: 'flex',
              flexDirection: 'column',
              gap: 1.2,
              boxShadow: '0 4px 20px rgba(0, 0, 0, 0.4)',
            }}
          >
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
              <FlashOnIcon sx={{ color: '#ffd21f', fontSize: '1.2rem' }} />
              <Typography sx={{ fontSize: '0.825rem', fontWeight: 800, color: '#ffd21f' }}>
                Instant Evaluation & Demo Access
              </Typography>
            </Box>
            <Typography sx={{ fontSize: '0.75rem', color: '#94a3b8', lineHeight: 1.4 }}>
              Instantly explore RepoMind Nexus with pre-seeded demo credentials without configuring OAuth.
            </Typography>
            <Button
              fullWidth
              variant="contained"
              onClick={handleDemoLogin}
              disabled={isLoading}
              startIcon={<AutoAwesomeIcon sx={{ fontSize: '1rem !important' }} />}
              sx={{
                background: '#ffd21f',
                color: '#050505',
                fontWeight: 800,
                fontSize: '0.825rem',
                py: 0.9,
                borderRadius: '8px',
                textTransform: 'none',
                boxShadow: '0 2px 10px rgba(255, 210, 31, 0.3)',
                '&:hover': {
                  background: '#ffe033',
                  boxShadow: '0 4px 16px rgba(255, 210, 31, 0.45)',
                },
              }}
            >
              ⚡ Explore with 1-Click Demo Account
            </Button>
          </Box>

          {/* Social Logins Section */}
          <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1.5, mb: 3 }}>
            {/* Google OAuth Button */}
            {hasGoogleOAuth ? (
              <Box
                sx={{
                  display: 'flex',
                  justifyContent: 'center',
                  width: '100%',
                  borderRadius: '10px',
                  overflow: 'hidden',
                  border: '1px solid rgba(255, 255, 255, 0.08)',
                  boxShadow: '0 2px 10px rgba(0,0,0,0.5)',
                  '& > div': { width: '100% !important', display: 'flex', justifyContent: 'center' },
                }}
              >
                <GoogleLogin
                  onSuccess={handleGoogleSuccess}
                  onError={handleGoogleError}
                  theme="filled_black"
                  size="large"
                  text="continue_with"
                  shape="rectangular"
                />
              </Box>
            ) : (
              <Button
                fullWidth
                variant="outlined"
                onClick={() => handleSocialDevLogin('google')}
                disabled={isLoading}
                sx={{
                  height: 44,
                  borderRadius: '10px',
                  borderColor: 'rgba(255, 255, 255, 0.12)',
                  color: '#ffffff',
                  textTransform: 'none',
                  fontWeight: 600,
                  fontSize: '0.875rem',
                  background: 'rgba(20, 20, 28, 0.7)',
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                  gap: 1.2,
                  transition: 'all 0.18s ease',
                  '&:hover': {
                    background: 'rgba(28, 28, 40, 0.95)',
                    borderColor: 'rgba(56, 189, 248, 0.45)',
                    color: '#38bdf8',
                  },
                }}
              >
                <svg width="18" height="18" viewBox="0 0 24 24">
                  <path
                    fill="#EA4335"
                    d="M12 5c1.6 0 3 .6 4.1 1.7l3.1-3.1C17.3 1.8 14.8 1 12 1 7.5 1 3.7 3.6 1.9 7.3l3.7 2.9C6.5 7.4 9 5 12 5z"
                  />
                  <path
                    fill="#4285F4"
                    d="M23.5 12.3c0-.8-.1-1.7-.2-2.3H12v4.6h6.5c-.3 1.5-1.1 2.8-2.4 3.7l3.7 2.9c2.2-2 3.7-5 3.7-8.9z"
                  />
                  <path
                    fill="#FBBC05"
                    d="M5.6 14.8c-.2-.7-.4-1.5-.4-2.3s.2-1.6.4-2.3L1.9 7.3C.7 9.7 0 10.8 0 12.5s.7 2.8 1.9 5.2l3.7-2.9z"
                  />
                  <path
                    fill="#34A853"
                    d="M12 24c3.2 0 6-1.1 8-3l-3.7-2.9c-1.1.7-2.5 1.2-4.3 1.2-3 0-5.5-2.4-6.4-5.2L1.9 17C3.7 20.7 7.5 24 12 24z"
                  />
                </svg>
                Continue with Google{' '}
                <span style={{ color: '#38bdf8', fontSize: '0.75rem', fontWeight: 700 }}>(Dev Mode)</span>
              </Button>
            )}

            {/* GitHub OAuth Button */}
            <Button
              fullWidth
              variant="outlined"
              startIcon={<GitHubIcon sx={{ color: '#ffffff' }} />}
              onClick={hasGitHubOAuth ? handleGitHubRedirect : () => handleSocialDevLogin('github')}
              disabled={isLoading}
              sx={{
                height: 44,
                borderRadius: '10px',
                borderColor: 'rgba(255, 255, 255, 0.12)',
                color: '#ffffff',
                textTransform: 'none',
                fontWeight: 600,
                fontSize: '0.875rem',
                background: 'rgba(20, 20, 28, 0.7)',
                transition: 'all 0.18s ease',
                '&:hover': {
                  background: 'rgba(28, 28, 40, 0.95)',
                  borderColor: 'rgba(56, 189, 248, 0.45)',
                  color: '#38bdf8',
                  '& .MuiButton-startIcon': { color: '#38bdf8' },
                },
              }}
            >
              Continue with GitHub{' '}
              {hasGitHubOAuth ? (
                ''
              ) : (
                <span style={{ color: '#38bdf8', fontSize: '0.75rem', fontWeight: 700, marginLeft: 6 }}>
                  (Dev Mode)
                </span>
              )}
            </Button>
          </Box>

          <Divider
            sx={{
              borderColor: 'rgba(255, 255, 255, 0.08)',
              color: '#64748b',
              fontSize: '0.7rem',
              my: 2.8,
              textTransform: 'uppercase',
              letterSpacing: '1px',
              fontWeight: 700,
            }}
          >
            or continue with email
          </Divider>

          {/* Email / Password Form */}
          <Box component="form" onSubmit={handleEmailSubmit} sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
            {isSignUp && (
              <Box sx={{ display: 'flex', gap: 1.5 }}>
                <Box sx={{ flex: 1 }}>
                  <Typography sx={{ fontSize: '0.78rem', color: '#94a3b8', mb: 0.8, fontWeight: 600 }}>
                    First Name
                  </Typography>
                  <TextField
                    fullWidth
                    value={firstName}
                    onChange={(e) => setFirstName(e.target.value)}
                    placeholder="John"
                    variant="outlined"
                    size="small"
                    sx={{
                      '& .MuiOutlinedInput-root': {
                        color: '#ffffff',
                        background: 'rgba(10, 10, 14, 0.85)',
                        borderRadius: '10px',
                        '& fieldset': { borderColor: 'rgba(255, 255, 255, 0.1)' },
                        '&:hover fieldset': { borderColor: 'rgba(255, 255, 255, 0.2)' },
                        '&.Mui-focused fieldset': { borderColor: '#ffd21f' },
                      },
                      '& input::placeholder': { color: '#64748b', opacity: 1 },
                    }}
                  />
                </Box>
                <Box sx={{ flex: 1 }}>
                  <Typography sx={{ fontSize: '0.78rem', color: '#94a3b8', mb: 0.8, fontWeight: 600 }}>
                    Last Name
                  </Typography>
                  <TextField
                    fullWidth
                    value={lastName}
                    onChange={(e) => setLastName(e.target.value)}
                    placeholder="Doe"
                    variant="outlined"
                    size="small"
                    sx={{
                      '& .MuiOutlinedInput-root': {
                        color: '#ffffff',
                        background: 'rgba(10, 10, 14, 0.85)',
                        borderRadius: '10px',
                        '& fieldset': { borderColor: 'rgba(255, 255, 255, 0.1)' },
                        '&:hover fieldset': { borderColor: 'rgba(255, 255, 255, 0.2)' },
                        '&.Mui-focused fieldset': { borderColor: '#ffd21f' },
                      },
                      '& input::placeholder': { color: '#64748b', opacity: 1 },
                    }}
                  />
                </Box>
              </Box>
            )}

            <Box>
              <Typography sx={{ fontSize: '0.78rem', color: '#94a3b8', mb: 0.8, fontWeight: 600 }}>
                Email address
              </Typography>
              <TextField
                fullWidth
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="developer@example.com"
                variant="outlined"
                size="small"
                type="email"
                required
                sx={{
                  '& .MuiOutlinedInput-root': {
                    color: '#ffffff',
                    background: 'rgba(10, 10, 14, 0.85)',
                    borderRadius: '10px',
                    '& fieldset': { borderColor: 'rgba(255, 255, 255, 0.1)' },
                    '&:hover fieldset': { borderColor: 'rgba(255, 255, 255, 0.2)' },
                    '&.Mui-focused fieldset': { borderColor: '#ffd21f' },
                  },
                  '& input::placeholder': { color: '#64748b', opacity: 1 },
                }}
              />
            </Box>

            <Box>
              <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', mb: 0.8 }}>
                <Typography sx={{ fontSize: '0.78rem', color: '#94a3b8', fontWeight: 600 }}>
                  Password
                </Typography>
                {!isSignUp && (
                  <Typography
                    onClick={() => {
                      setEmail('demo@repomind.io');
                      setPassword('RepoMind2026!');
                    }}
                    sx={{
                      fontSize: '0.72rem',
                      color: '#ffd21f',
                      fontWeight: 700,
                      cursor: 'pointer',
                      '&:hover': { textDecoration: 'underline' },
                    }}
                  >
                    Use demo credentials
                  </Typography>
                )}
              </Box>
              <TextField
                fullWidth
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                type="password"
                placeholder="••••••••"
                variant="outlined"
                size="small"
                required
                sx={{
                  '& .MuiOutlinedInput-root': {
                    color: '#ffffff',
                    background: 'rgba(10, 10, 14, 0.85)',
                    borderRadius: '10px',
                    '& fieldset': { borderColor: 'rgba(255, 255, 255, 0.1)' },
                    '&:hover fieldset': { borderColor: 'rgba(255, 255, 255, 0.2)' },
                    '&.Mui-focused fieldset': { borderColor: '#ffd21f' },
                  },
                  '& input::placeholder': { color: '#64748b', opacity: 1 },
                }}
              />
            </Box>

            <Button
              type="submit"
              fullWidth
              variant="contained"
              disabled={isLoading}
              endIcon={<ArrowForwardIcon />}
              sx={{
                mt: 1.2,
                height: 44,
                borderRadius: '10px',
                background: 'linear-gradient(135deg, #ffd21f 0%, #f59e0b 100%)',
                color: '#050507',
                fontWeight: 800,
                textTransform: 'none',
                fontSize: '0.925rem',
                boxShadow: '0 4px 18px rgba(255, 210, 31, 0.3)',
                '&:hover': {
                  background: 'linear-gradient(135deg, #ffe033 0%, #fbbf24 100%)',
                  boxShadow: '0 6px 24px rgba(255, 210, 31, 0.45)',
                },
                '&:disabled': { opacity: 0.5 },
              }}
            >
              {isSignUp ? 'Sign Up' : 'Sign In'}
            </Button>
          </Box>

          {/* Toggle Sign In / Sign Up */}
          <Box sx={{ textAlign: 'center', mt: 3.5 }}>
            <Typography sx={{ color: '#64748b', fontSize: '0.85rem' }}>
              {isSignUp ? 'Already have an account?' : "Don't have an account?"}{' '}
              <Typography
                component="span"
                onClick={() => setIsSignUp(!isSignUp)}
                sx={{
                  color: '#ffd21f',
                  fontWeight: 700,
                  cursor: 'pointer',
                  fontSize: '0.85rem',
                  '&:hover': { textDecoration: 'underline' },
                }}
              >
                {isSignUp ? 'Sign In' : 'Sign Up'}
              </Typography>
            </Typography>
          </Box>
        </Card>
      </Container>
    </Box>
  );
};

export default LoginPage;
