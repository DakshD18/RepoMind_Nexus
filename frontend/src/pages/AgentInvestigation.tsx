import React, { useState, useEffect, useRef, useCallback } from 'react';
import { useParams, useNavigate, useSearchParams } from 'react-router-dom';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter';
import { vscDarkPlus } from 'react-syntax-highlighter/dist/esm/styles/prism';
import {
  Box,
  Typography,
  Card,
  InputBase,
  Button,
  IconButton,
  CircularProgress,
  Tooltip,
  Alert,
  Chip,
  Select,
  MenuItem,
  FormControl,
} from '@mui/material';

import ArrowBackIcon from '@mui/icons-material/ArrowBack';
import AutoAwesomeIcon from '@mui/icons-material/AutoAwesome';
import FlashOnIcon from '@mui/icons-material/FlashOn';
import ContentCopyIcon from '@mui/icons-material/ContentCopy';
import CheckIcon from '@mui/icons-material/Check';
import DownloadIcon from '@mui/icons-material/Download';
import ShieldOutlinedIcon from '@mui/icons-material/ShieldOutlined';
import AccountTreeOutlinedIcon from '@mui/icons-material/AccountTreeOutlined';
import HistoryIcon from '@mui/icons-material/History';
import CheckCircleOutlineOutlinedIcon from '@mui/icons-material/CheckCircleOutlineOutlined';
import ErrorOutlineOutlinedIcon from '@mui/icons-material/ErrorOutlineOutlined';
import AccessTimeIcon from '@mui/icons-material/AccessTime';
import LayersOutlinedIcon from '@mui/icons-material/LayersOutlined';
import InsertDriveFileOutlinedIcon from '@mui/icons-material/InsertDriveFileOutlined';
import GitHubIcon from '@mui/icons-material/GitHub';
import toast from 'react-hot-toast';

import { DashboardLayout } from '../layouts/DashboardLayout';
import { AgentTraceTimeline, CitationBadge } from '../components/agent';
import { getRepository, investigateRepository } from '../services/api';
import type { Repository, AgentInvestigationResponse } from '../types';

// ─── Markdown Code Block ─────────────────────────────────────────────────────

const CodeBlock = ({ children, className }: { children?: React.ReactNode; className?: string }) => {
  const [copied, setCopied] = useState(false);
  const match = /language-(\w+)/.exec(className || '');
  const code = String(children).replace(/\n$/, '');

  const handleCopy = () => {
    navigator.clipboard.writeText(code);
    setCopied(true);
    toast.success('Code copied to clipboard');
    setTimeout(() => setCopied(false), 2000);
  };

  if (match) {
    return (
      <Box sx={{ position: 'relative', my: 2 }}>
        <Box
          sx={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            px: 2,
            py: 0.8,
            backgroundColor: '#0d0e15',
            borderTopLeftRadius: '8px',
            borderTopRightRadius: '8px',
            border: '1px solid rgba(255, 255, 255, 0.08)',
            borderBottom: 'none',
          }}
        >
          <Typography sx={{ fontSize: '0.75rem', color: '#38bdf8', fontFamily: 'monospace', fontWeight: 700 }}>
            {match[1].toUpperCase()}
          </Typography>
          <IconButton size="small" onClick={handleCopy} sx={{ color: '#94a3b8', p: 0.3 }}>
            {copied ? <CheckIcon sx={{ fontSize: 14, color: '#10b981' }} /> : <ContentCopyIcon sx={{ fontSize: 14 }} />}
          </IconButton>
        </Box>
        <SyntaxHighlighter
          language={match[1]}
          style={vscDarkPlus}
          customStyle={{
            margin: 0,
            borderBottomLeftRadius: '8px',
            borderBottomRightRadius: '8px',
            backgroundColor: '#07070b',
            border: '1px solid rgba(255, 255, 255, 0.08)',
            lineHeight: 1.6,
          }}
        >
          {code}
        </SyntaxHighlighter>
      </Box>
    );
  }
  return (
    <code
      style={{
        background: 'rgba(56, 189, 248, 0.08)',
        color: '#38bdf8',
        border: '1px solid rgba(56, 189, 248, 0.25)',
        padding: '2px 6px',
        borderRadius: 5,
        fontSize: '0.85em',
        fontFamily: 'monospace',
      }}
    >
      {children}
    </code>
  );
};

const markdownComponents = {
  code: CodeBlock,
};

// ─── Preset Investigation Templates ──────────────────────────────────────────

const INVESTIGATION_TEMPLATES = [
  {
    id: 'auth-flow',
    title: 'Trace Auth & Token Security',
    icon: <ShieldOutlinedIcon sx={{ fontSize: '1.05rem', color: '#ffd21f' }} />,
    query:
      'Trace the complete authentication, token verification, and permission guardrail workflow across views, middleware, and models. Cite exact line ranges and symbol definitions.',
    description: 'Pinpoints authentication entry points, token decoders, and authorization checks.',
  },
  {
    id: 'arch-hubs',
    title: 'Audit High-Risk Hub Files',
    icon: <AccountTreeOutlinedIcon sx={{ fontSize: '1.05rem', color: '#38bdf8' }} />,
    query:
      'Identify the top architectural hub files with high blast radiuses, evaluate their downstream dependencies, and flag critical architectural coupling.',
    description: 'Maps the central static graph nodes and calculates transitive impact propagation.',
  },
  {
    id: 'git-churn',
    title: 'Inspect Churn & Technical Debt',
    icon: <HistoryIcon sx={{ fontSize: '1.05rem', color: '#ec4899' }} />,
    query:
      'Analyze the files with the highest commit churn, inspect recent commit histories and bug fixes, and assess potential technical debt or hotspot vulnerabilities.',
    description: 'Cross-examines git commit logs, code churn frequency, and maintenance risks.',
  },
];

// ─── Main AgentInvestigation Component ───────────────────────────────────────

export const AgentInvestigation: React.FC = () => {
  const { id } = useParams<{ id: string }>();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const repoId = parseInt(id || '0', 10);

  const [repository, setRepository] = useState<Repository | null>(null);
  const [query, setQuery] = useState('');
  const [maxIterations, setMaxIterations] = useState<number>(8);
  const [loading, setLoading] = useState(false);
  const [response, setResponse] = useState<AgentInvestigationResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [copiedReport, setCopiedReport] = useState(false);

  const autorunTriggered = useRef(false);
  const inputRef = useRef<HTMLInputElement>(null);

  // 1. Fetch Repository Metadata
  useEffect(() => {
    if (!repoId) return;
    getRepository(repoId)
      .then(setRepository)
      .catch(() => setError('Failed to load repository details.'));
  }, [repoId]);

  // 2. Handle URL Query Parameters (Deep Linking from Impact Analysis or Chat)
  useEffect(() => {
    const qParam = searchParams.get('query');
    const fParam = searchParams.get('file');
    const sParam = searchParams.get('symbol');
    const autorunParam = searchParams.get('autorun') === 'true';

    let initialQuery = '';
    if (qParam) {
      initialQuery = qParam;
    } else if (fParam) {
      if (sParam) {
        initialQuery = `Analyze the impact and call sites of modifying symbol '${sParam}' in file '${fParam}'. Trace all upstream callers, dependents, and risk factors.`;
      } else {
        initialQuery = `Analyze the blast radius, dependencies, and architectural risk of modifying file '${fParam}'. Identify all impacted downstream files and test coverage implications.`;
      }
    }

    if (initialQuery) {
      setQuery(initialQuery);
    }

    // Auto-execute if autorun is set and hasn't fired yet
    if (autorunParam && initialQuery && !autorunTriggered.current && !loading) {
      autorunTriggered.current = true;
      runInvestigation(initialQuery);
    }
  }, [searchParams]);

  // 3. Execute Deep Investigation
  const runInvestigation = useCallback(
    async (overrideQuery?: string) => {
      const q = (overrideQuery || query).trim();
      if (!q || loading || !repoId) return;

      setLoading(true);
      setError(null);

      try {
        const result = await investigateRepository(repoId, q, undefined, maxIterations, true);
        setResponse(result);
      } catch (err: unknown) {
        const axiosErr = err as { response?: { data?: { error?: string } } };
        setError(axiosErr?.response?.data?.error || 'Investigation failed. Please try again.');
      } finally {
        setLoading(false);
      }
    },
    [query, loading, repoId, maxIterations]
  );

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
      e.preventDefault();
      runInvestigation();
    }
  };

  const handleCopyReport = () => {
    if (!response) return;
    const reportText = `# Agent Investigation Report: ${response.title || query}\n\nStatus: ${
      response.status
    }\nTotal Duration: ${response.summary.total_duration_ms}ms\nSteps Executed: ${
      response.summary.total_steps
    }\n\n## Findings\n\n${response.answer}\n\n## Citations\n${response.evidence_citations
      .map(
        (c) =>
          `- ${c.file_path}${c.start_line ? `:L${c.start_line}-L${c.end_line}` : ''} (${c.symbol_name || 'file'})`
      )
      .join('\n')}`;

    navigator.clipboard.writeText(reportText);
    setCopiedReport(true);
    toast.success('Investigation report copied as Markdown');
    setTimeout(() => setCopiedReport(false), 2000);
  };

  const handleDownloadMarkdown = () => {
    if (!response) return;
    const blob = new Blob([response.answer], { type: 'text/markdown;charset=utf-8;' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `repomind-investigation-${Date.now()}.md`;
    link.click();
    URL.revokeObjectURL(url);
    toast.success('Report downloaded');
  };

  return (
    <DashboardLayout>
      <Box sx={{ p: { xs: 2, md: 3 }, minHeight: '100%', display: 'flex', flexDirection: 'column' }}>
        {/* ─── Breadcrumb & Header ───────────────────────────────────────── */}
        <Box
          sx={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            flexWrap: 'wrap',
            gap: 2,
            mb: 2.5,
          }}
        >
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
            <IconButton
              onClick={() => navigate(`/repository/${repoId}`)}
              size="small"
              sx={{
                color: '#94a3b8',
                border: '1px solid rgba(255, 255, 255, 0.08)',
                borderRadius: '8px',
                '&:hover': { color: '#ffffff', borderColor: '#ffd21f' },
              }}
            >
              <ArrowBackIcon sx={{ fontSize: '1.1rem' }} />
            </IconButton>

            <Box>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                <Typography sx={{ fontSize: '1.25rem', fontWeight: 800, color: '#ffffff', letterSpacing: '-0.02em' }}>
                  Agentic Investigation Hub
                </Typography>
                <Chip
                  icon={<FlashOnIcon sx={{ fontSize: '0.9rem !important', color: '#050505 !important' }} />}
                  label="DEEP REACT ENGINE"
                  size="small"
                  sx={{
                    background: '#ffd21f',
                    color: '#050505',
                    fontWeight: 800,
                    fontSize: '0.68rem',
                    height: 22,
                  }}
                />
              </Box>
              <Typography sx={{ fontSize: '0.78rem', color: '#94a3b8', mt: 0.2 }}>
                Autonomous multi-turn reasoning engine that searches, slices, and verifies static and dynamic facts.
              </Typography>
            </Box>
          </Box>

          {/* Repo metadata badge */}
          {repository && (
            <Box
              sx={{
                display: 'flex',
                alignItems: 'center',
                gap: 1,
                px: 1.5,
                py: 0.6,
                borderRadius: '10px',
                background: 'rgba(255, 255, 255, 0.03)',
                border: '1px solid rgba(255, 255, 255, 0.08)',
              }}
            >
              <GitHubIcon sx={{ fontSize: '0.9rem', color: '#ffd21f' }} />
              <Typography sx={{ fontSize: '0.78rem', color: '#e2e8f0', fontFamily: 'monospace', fontWeight: 600 }}>
                {repository.owner}/{repository.name}
              </Typography>
            </Box>
          )}
        </Box>

        {/* ─── Preset Templates Bar ────────────────────────────────────────── */}
        <Box sx={{ mb: 3 }}>
          <Typography sx={{ fontSize: '0.72rem', color: '#64748b', fontWeight: 700, mb: 1, letterSpacing: '0.05em' }}>
            PRESET INVESTIGATION TEMPLATES
          </Typography>
          <Box
            sx={{
              display: 'grid',
              gridTemplateColumns: { xs: '1fr', md: 'repeat(3, 1fr)' },
              gap: 1.5,
            }}
          >
            {INVESTIGATION_TEMPLATES.map((tmpl) => (
              <Card
                key={tmpl.id}
                onClick={() => {
                  setQuery(tmpl.query);
                  runInvestigation(tmpl.query);
                }}
                sx={{
                  p: 1.8,
                  background: 'rgba(17, 18, 24, 0.7)',
                  border: '1px solid rgba(255, 255, 255, 0.08)',
                  borderRadius: '12px',
                  cursor: 'pointer',
                  transition: 'all 0.2s ease',
                  '&:hover': {
                    borderColor: 'rgba(255, 210, 31, 0.4)',
                    background: 'rgba(24, 24, 34, 0.9)',
                    transform: 'translateY(-1px)',
                  },
                }}
              >
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 0.6 }}>
                  {tmpl.icon}
                  <Typography sx={{ fontSize: '0.825rem', fontWeight: 700, color: '#ffffff' }}>
                    {tmpl.title}
                  </Typography>
                </Box>
                <Typography sx={{ fontSize: '0.74rem', color: '#94a3b8', lineHeight: 1.4 }}>
                  {tmpl.description}
                </Typography>
              </Card>
            ))}
          </Box>
        </Box>

        {/* ─── Error Alert ─────────────────────────────────────────────────── */}
        {error && (
          <Alert
            severity="error"
            onClose={() => setError(null)}
            sx={{
              mb: 2.5,
              background: '#1a1012',
              border: '1px solid #ef4444',
              color: '#fca5a5',
              borderRadius: '10px',
            }}
          >
            {error}
          </Alert>
        )}

        {/* ─── Split-Pane Workspace ────────────────────────────────────────── */}
        <Box
          sx={{
            display: 'grid',
            gridTemplateColumns: { xs: '1fr', lg: '45% 55%' },
            gap: 2.5,
            flex: 1,
            alignItems: 'start',
          }}
        >
          {/* ── LEFT PANE: Console & Live Trace ────────────────────────────── */}
          <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2.5 }}>
            {/* Query Console Card */}
            <Card
              sx={{
                p: 2.5,
                background: '#111218',
                border: '1px solid rgba(255, 210, 31, 0.35)',
                borderRadius: '14px',
                boxShadow: '0 8px 30px rgba(0, 0, 0, 0.4)',
              }}
            >
              <Typography sx={{ fontSize: '0.75rem', fontWeight: 700, color: '#ffd21f', mb: 1 }}>
                INVESTIGATION OBJECTIVE & SCOPE
              </Typography>

              <InputBase
                inputRef={inputRef}
                multiline
                rows={4}
                fullWidth
                placeholder="Ask RepoMind Nexus to autonomously investigate a file, call-tree, or risk surface..."
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                onKeyDown={handleKeyDown}
                disabled={loading}
                sx={{
                  color: '#ffffff',
                  fontSize: '0.88rem',
                  lineHeight: 1.6,
                  p: 1.2,
                  borderRadius: '8px',
                  background: 'rgba(0, 0, 0, 0.35)',
                  border: '1px solid rgba(255, 255, 255, 0.08)',
                  mb: 2,
                  '& textarea::placeholder': { color: '#64748b', opacity: 1 },
                }}
              />

              <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 1.5 }}>
                {/* Max Iterations Control */}
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                  <Typography sx={{ fontSize: '0.72rem', color: '#94a3b8', fontWeight: 600 }}>
                    Step Limit:
                  </Typography>
                  <FormControl size="small">
                    <Select
                      value={maxIterations}
                      onChange={(e) => setMaxIterations(Number(e.target.value))}
                      disabled={loading}
                      sx={{
                        color: '#ffd21f',
                        fontSize: '0.75rem',
                        fontWeight: 700,
                        background: 'rgba(255, 255, 255, 0.03)',
                        borderRadius: '6px',
                        '& .MuiSelect-select': { py: 0.5, px: 1.2 },
                        '& .MuiOutlinedInput-notchedOutline': { borderColor: 'rgba(255, 255, 255, 0.12)' },
                      }}
                    >
                      {[3, 5, 8, 10, 12].map((n) => (
                        <MenuItem key={n} value={n} sx={{ fontSize: '0.75rem' }}>
                          {n} iterations
                        </MenuItem>
                      ))}
                    </Select>
                  </FormControl>
                </Box>

                {/* Launch Button */}
                <Button
                  variant="contained"
                  onClick={() => runInvestigation()}
                  disabled={loading || !query.trim()}
                  startIcon={
                    loading ? (
                      <CircularProgress size={16} sx={{ color: '#050505' }} />
                    ) : (
                      <AutoAwesomeIcon sx={{ fontSize: '1rem' }} />
                    )
                  }
                  sx={{
                    background: '#ffd21f',
                    color: '#050505',
                    fontWeight: 800,
                    fontSize: '0.825rem',
                    textTransform: 'none',
                    px: 2.5,
                    py: 0.9,
                    borderRadius: '8px',
                    '&:hover': { background: '#ffe033' },
                    '&.Mui-disabled': { background: '#262626', color: '#64748b' },
                  }}
                >
                  {loading ? 'Investigating...' : 'Run Investigation'}
                </Button>
              </Box>

              <Typography sx={{ fontSize: '0.68rem', color: '#64748b', mt: 1.5, textAlign: 'right' }}>
                Tip: Press <span style={{ color: '#ffd21f', fontWeight: 700 }}>⌘ + Enter</span> to launch.
              </Typography>
            </Card>

            {/* ReAct Execution Timeline */}
            <Card
              sx={{
                p: 2,
                background: '#111218',
                border: '1px solid rgba(255, 255, 255, 0.08)',
                borderRadius: '14px',
              }}
            >
              <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mb: 1.5, px: 0.5 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                  <LayersOutlinedIcon sx={{ fontSize: '1.1rem', color: '#38bdf8' }} />
                  <Typography sx={{ fontSize: '0.85rem', fontWeight: 800, color: '#ffffff' }}>
                    ReAct Execution Trace
                  </Typography>
                </Box>

                {response?.investigation_trace && (
                  <Chip
                    label={`${response.investigation_trace.length} Steps`}
                    size="small"
                    sx={{
                      background: 'rgba(56, 189, 248, 0.12)',
                      color: '#38bdf8',
                      fontWeight: 700,
                      fontSize: '0.68rem',
                      height: 20,
                    }}
                  />
                )}
              </Box>

              {loading ? (
                <Box sx={{ py: 6, display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 2 }}>
                  <CircularProgress size={28} sx={{ color: '#ffd21f' }} />
                  <Typography sx={{ fontSize: '0.825rem', color: '#94a3b8' }}>
                    ReAct engine is executing autonomous tool reasoning...
                  </Typography>
                </Box>
              ) : response?.investigation_trace && response.investigation_trace.length > 0 ? (
                <AgentTraceTimeline trace={response.investigation_trace} summary={response.summary} defaultExpanded={true} />
              ) : (
                <Box sx={{ py: 6, textAlign: 'center' }}>
                  <Typography sx={{ fontSize: '0.8rem', color: '#64748b' }}>
                    Enter an objective above or click a template to start. The autonomous agent will record every reasoning
                    step, tool execution, and observation here.
                  </Typography>
                </Box>
              )}
            </Card>
          </Box>

          {/* ── RIGHT PANE: Synthesized Report & Evidence ──────────────────── */}
          <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2.5 }}>
            {response ? (
              <Card
                sx={{
                  p: 3,
                  background: '#111218',
                  border: '1px solid rgba(255, 210, 31, 0.25)',
                  borderRadius: '14px',
                  boxShadow: '0 8px 30px rgba(0, 0, 0, 0.5)',
                }}
              >
                {/* Report Header & Action Bar */}
                <Box
                  sx={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    flexWrap: 'wrap',
                    gap: 1.5,
                    pb: 2,
                    borderBottom: '1px solid rgba(255, 255, 255, 0.08)',
                    mb: 2.5,
                  }}
                >
                  <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.2 }}>
                    <Chip
                      icon={
                        response.status === 'completed' ? (
                          <CheckCircleOutlineOutlinedIcon sx={{ fontSize: '0.9rem !important', color: '#10b981 !important' }} />
                        ) : (
                          <ErrorOutlineOutlinedIcon sx={{ fontSize: '0.9rem !important', color: '#f59e0b !important' }} />
                        )
                      }
                      label={response.status.toUpperCase()}
                      size="small"
                      sx={{
                        background: response.status === 'completed' ? 'rgba(16, 185, 129, 0.12)' : 'rgba(245, 158, 11, 0.12)',
                        color: response.status === 'completed' ? '#10b981' : '#f59e0b',
                        fontWeight: 800,
                        fontSize: '0.7rem',
                        border: `1px solid ${response.status === 'completed' ? 'rgba(16, 185, 129, 0.3)' : 'rgba(245, 158, 11, 0.3)'}`,
                      }}
                    />

                    <Typography sx={{ fontSize: '0.825rem', color: '#94a3b8', display: 'flex', alignItems: 'center', gap: 0.5 }}>
                      <AccessTimeIcon sx={{ fontSize: 14 }} />
                      {(response.summary.total_duration_ms / 1000).toFixed(2)}s
                    </Typography>
                  </Box>

                  <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                    <Tooltip title="Copy report as Markdown">
                      <IconButton
                        size="small"
                        onClick={handleCopyReport}
                        sx={{
                          color: copiedReport ? '#10b981' : '#94a3b8',
                          border: '1px solid rgba(255, 255, 255, 0.1)',
                          borderRadius: '8px',
                        }}
                      >
                        {copiedReport ? <CheckIcon sx={{ fontSize: 16 }} /> : <ContentCopyIcon sx={{ fontSize: 16 }} />}
                      </IconButton>
                    </Tooltip>

                    <Tooltip title="Download Markdown file">
                      <IconButton
                        size="small"
                        onClick={handleDownloadMarkdown}
                        sx={{
                          color: '#94a3b8',
                          border: '1px solid rgba(255, 255, 255, 0.1)',
                          borderRadius: '8px',
                        }}
                      >
                        <DownloadIcon sx={{ fontSize: 16 }} />
                      </IconButton>
                    </Tooltip>
                  </Box>
                </Box>

                {/* Evidence Citations Section */}
                {response.evidence_citations && response.evidence_citations.length > 0 && (
                  <Box sx={{ mb: 3 }}>
                    <Typography
                      sx={{
                        fontSize: '0.7rem',
                        fontWeight: 800,
                        color: '#38bdf8',
                        letterSpacing: '0.05em',
                        mb: 1.2,
                      }}
                    >
                      VERIFIED EVIDENCE CITATIONS ({response.evidence_citations.length})
                    </Typography>
                    <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.8 }}>
                      {response.evidence_citations.map((cite, idx) => (
                        <CitationBadge key={idx} citation={cite} />
                      ))}
                    </Box>
                  </Box>
                )}

                {/* Markdown Answer Body */}
                <Typography sx={{ fontSize: '0.72rem', fontWeight: 800, color: '#64748b', mb: 1 }}>
                  SYNTHESIZED INTELLIGENCE FINDINGS
                </Typography>
                <Box
                  sx={{
                    color: '#e2e8f0',
                    fontSize: '0.92rem',
                    lineHeight: 1.75,
                    '& p': { margin: '8px 0' },
                    '& h1, & h2, & h3': { color: '#ffffff', marginTop: '16px', marginBottom: '8px', fontWeight: 700 },
                    '& ul, & ol': { paddingLeft: '22px', margin: '8px 0' },
                    '& li': { marginBottom: '4px' },
                    '& a': { color: '#ffd21f', textDecoration: 'none', '&:hover': { textDecoration: 'underline' } },
                  }}
                >
                  <ReactMarkdown remarkPlugins={[remarkGfm]} components={markdownComponents}>
                    {response.answer}
                  </ReactMarkdown>
                </Box>

                {/* Visited Files Footer */}
                {response.visited_files && response.visited_files.length > 0 && (
                  <Box sx={{ mt: 3, pt: 2, borderTop: '1px solid rgba(255, 255, 255, 0.08)' }}>
                    <Typography sx={{ fontSize: '0.68rem', color: '#64748b', fontWeight: 700, mb: 1 }}>
                      FILES VISITED ({response.visited_files.length})
                    </Typography>
                    <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.6 }}>
                      {response.visited_files.map((file, idx) => (
                        <Chip
                          key={idx}
                          icon={<InsertDriveFileOutlinedIcon sx={{ fontSize: '0.8rem !important', color: '#94a3b8' }} />}
                          label={file}
                          size="small"
                          sx={{
                            background: 'rgba(255, 255, 255, 0.03)',
                            border: '1px solid rgba(255, 255, 255, 0.08)',
                            color: '#cbd5e1',
                            fontFamily: 'monospace',
                            fontSize: '0.7rem',
                            height: 22,
                          }}
                        />
                      ))}
                    </Box>
                  </Box>
                )}

                {/* Tools Utilized Breakdown */}
                {response.tools_used && response.tools_used.length > 0 && (
                  <Box sx={{ mt: 2, pt: 1.5 }}>
                    <Typography sx={{ fontSize: '0.68rem', color: '#64748b', fontWeight: 700, mb: 0.8 }}>
                      TOOLS UTILIZED
                    </Typography>
                    <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.6 }}>
                      {response.tools_used.map((tool, idx) => (
                        <Chip
                          key={idx}
                          label={tool}
                          size="small"
                          sx={{
                            background: 'rgba(255, 210, 31, 0.06)',
                            border: '1px solid rgba(255, 210, 31, 0.2)',
                            color: '#ffd21f',
                            fontFamily: 'monospace',
                            fontSize: '0.68rem',
                            fontWeight: 700,
                            height: 20,
                          }}
                        />
                      ))}
                    </Box>
                  </Box>
                )}
              </Card>
            ) : (
              <Card
                sx={{
                  p: 6,
                  background: '#111218',
                  border: '1px solid rgba(255, 255, 255, 0.08)',
                  borderRadius: '14px',
                  display: 'flex',
                  flexDirection: 'column',
                  alignItems: 'center',
                  justifyContent: 'center',
                  textAlign: 'center',
                  minHeight: 400,
                }}
              >
                <Box
                  sx={{
                    width: 54,
                    height: 54,
                    borderRadius: '14px',
                    background: 'linear-gradient(135deg, #181824 0%, #0d0d12 100%)',
                    border: '1px solid rgba(255, 210, 31, 0.35)',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    mb: 2.5,
                  }}
                >
                  <AutoAwesomeIcon sx={{ fontSize: 26, color: '#ffd21f' }} />
                </Box>
                <Typography sx={{ fontSize: '1rem', fontWeight: 700, color: '#ffffff', mb: 0.8 }}>
                  No Investigation Executed Yet
                </Typography>
                <Typography sx={{ fontSize: '0.8rem', color: '#94a3b8', maxWidth: 420, lineHeight: 1.6 }}>
                  Select one of the preset templates or enter an objective in the console to trigger an autonomous deep dive
                  across this repository's codebase.
                </Typography>
              </Card>
            )}
          </Box>
        </Box>
      </Box>
    </DashboardLayout>
  );
};
