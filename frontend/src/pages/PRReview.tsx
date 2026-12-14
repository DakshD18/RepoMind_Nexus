import React, { useState, useEffect, useMemo, useCallback } from 'react';
import { useParams, useNavigate, useLocation, useSearchParams } from 'react-router-dom';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter';
import { vscDarkPlus } from 'react-syntax-highlighter/dist/esm/styles/prism';
import {
  Box,
  Typography,
  Card,
  TextField,
  Button,
  IconButton,
  CircularProgress,
  Tooltip,
  Alert,
  Chip,
  Switch,
  FormControlLabel,
  Autocomplete,
  Collapse,
} from '@mui/material';

import ArrowBackIcon from '@mui/icons-material/ArrowBack';
import ShieldOutlinedIcon from '@mui/icons-material/ShieldOutlined';
import AccountTreeOutlinedIcon from '@mui/icons-material/AccountTreeOutlined';
import VerifiedUserOutlinedIcon from '@mui/icons-material/VerifiedUserOutlined';
import GavelOutlinedIcon from '@mui/icons-material/GavelOutlined';
import AssignmentTurnedInOutlinedIcon from '@mui/icons-material/AssignmentTurnedInOutlined';
import PlayArrowIcon from '@mui/icons-material/PlayArrow';
import CheckCircleOutlineOutlinedIcon from '@mui/icons-material/CheckCircleOutlineOutlined';
import CancelOutlinedIcon from '@mui/icons-material/CancelOutlined';
import ContentCopyIcon from '@mui/icons-material/ContentCopy';
import CheckIcon from '@mui/icons-material/Check';
import DownloadIcon from '@mui/icons-material/Download';
import ExpandMoreIcon from '@mui/icons-material/ExpandMore';
import ExpandLessIcon from '@mui/icons-material/ExpandLess';
import LoopIcon from '@mui/icons-material/Loop';
import AddIcon from '@mui/icons-material/Add';
import LayersIcon from '@mui/icons-material/Layers';
import BugReportOutlinedIcon from '@mui/icons-material/BugReportOutlined';
import AccessTimeIcon from '@mui/icons-material/AccessTime';
import GitHubIcon from '@mui/icons-material/GitHub';
import WarningAmberOutlinedIcon from '@mui/icons-material/WarningAmberOutlined';
import InsertDriveFileOutlinedIcon from '@mui/icons-material/InsertDriveFileOutlined';
import toast from 'react-hot-toast';

import { DashboardLayout } from '../layouts/DashboardLayout';
import { CitationBadge } from '../components/agent';
import {
  getRepository,
  getImpactFiles,
  startPRReview,
  resumePRReview,
} from '../services/api';
import type {
  Repository,
  PRReviewResponse,
  PRSeverity,
  SecurityFinding,
  AgentTraceEntry,
} from '../types';

// ─── Markdown Code Block Renderer ────────────────────────────────────────────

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
          <Typography sx={{ fontSize: '0.75rem', color: '#ffd21f', fontFamily: 'monospace', fontWeight: 700 }}>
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
        background: 'rgba(255, 210, 31, 0.08)',
        color: '#ffd21f',
        border: '1px solid rgba(255, 210, 31, 0.25)',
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

// ─── Visual Helpers ──────────────────────────────────────────────────────────

const SEVERITY_STYLES: Record<
  PRSeverity,
  { color: string; bg: string; border: string; label: string }
> = {
  critical: {
    color: '#f87171',
    bg: 'rgba(239, 68, 68, 0.14)',
    border: 'rgba(239, 68, 68, 0.4)',
    label: 'CRITICAL',
  },
  high: {
    color: '#fb923c',
    bg: 'rgba(249, 115, 22, 0.14)',
    border: 'rgba(249, 115, 22, 0.4)',
    label: 'HIGH',
  },
  medium: {
    color: '#fbbf24',
    bg: 'rgba(245, 158, 11, 0.14)',
    border: 'rgba(245, 158, 11, 0.4)',
    label: 'MEDIUM',
  },
  low: {
    color: '#38bdf8',
    bg: 'rgba(56, 189, 248, 0.14)',
    border: 'rgba(56, 189, 248, 0.4)',
    label: 'LOW',
  },
};

const getSeverityStyle = (severity: string) =>
  SEVERITY_STYLES[(severity || 'low').toLowerCase() as PRSeverity] || SEVERITY_STYLES.low;

const PIPELINE_STAGES = [
  {
    node: 'diff_impact_node',
    label: 'Diff & Impact',
    subtitle: 'Blast radius & AST',
    icon: <AccountTreeOutlinedIcon sx={{ fontSize: '1rem' }} />,
  },
  {
    node: 'security_reviewer_node',
    label: 'Security Reviewer',
    subtitle: 'Vulnerability audit',
    icon: <ShieldOutlinedIcon sx={{ fontSize: '1rem' }} />,
  },
  {
    node: 'citation_verifier_node',
    label: 'Citation Verifier',
    subtitle: 'Line & evidence check',
    icon: <VerifiedUserOutlinedIcon sx={{ fontSize: '1rem' }} />,
  },
  {
    node: 'human_approval_node',
    label: 'Human Approval',
    subtitle: 'HITL pause gate',
    icon: <GavelOutlinedIcon sx={{ fontSize: '1rem' }} />,
  },
  {
    node: 'finalize_report_node',
    label: 'Final Report',
    subtitle: 'Markdown summary',
    icon: <AssignmentTurnedInOutlinedIcon sx={{ fontSize: '1rem' }} />,
  },
];

// ─── Main PRReview Page Component ────────────────────────────────────────────

export const PRReview: React.FC = () => {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams] = useSearchParams();
  const repoId = parseInt(id || '0', 10);

  const [repository, setRepository] = useState<Repository | null>(null);
  const [availableFiles, setAvailableFiles] = useState<string[]>([]);
  const [loadingFiles, setLoadingFiles] = useState<boolean>(false);

  // Form / Config State
  const [changedFiles, setChangedFiles] = useState<string[]>([]);
  const [manualFileInput, setManualFileInput] = useState<string>('');
  const [prTitle, setPrTitle] = useState<string>('');
  const [prDescription, setPrDescription] = useState<string>('');
  const [requireApproval, setRequireApproval] = useState<boolean>(true);

  // Execution & HITL State
  const [loading, setLoading] = useState<boolean>(false);
  const [resuming, setResuming] = useState<boolean>(false);
  const [response, setResponse] = useState<PRReviewResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reviewerFeedback, setReviewerFeedback] = useState<string>('');
  const [traceExpanded, setTraceExpanded] = useState<boolean>(true);
  const [copiedReport, setCopiedReport] = useState<boolean>(false);

  // 1. Load repository metadata & file list
  useEffect(() => {
    if (!repoId) return;

    getRepository(repoId)
      .then(setRepository)
      .catch(() => setError('Failed to load repository details.'));

    setLoadingFiles(true);
    getImpactFiles(repoId)
      .then((res) => {
        setAvailableFiles(res.files || []);
      })
      .catch(() => {
        // Non-fatal: users can still type manual repo-relative file paths
      })
      .finally(() => setLoadingFiles(false));
  }, [repoId]);

  // 2. Pre-populate changed_files from ImpactAnalysis location state or ?files= query param
  useEffect(() => {
    const stateFiles = (location.state as { selectedFiles?: string[] } | null)?.selectedFiles;
    const queryFilesRaw = searchParams.get('files');
    const queryFiles = queryFilesRaw
      ? queryFilesRaw
          .split(',')
          .map((s) => s.trim())
          .filter(Boolean)
      : [];

    const initial = stateFiles && stateFiles.length > 0 ? stateFiles : queryFiles;
    if (initial.length > 0) {
      setChangedFiles((prev) => Array.from(new Set([...prev, ...initial])));
    }
  }, [location.state, searchParams]);

  // 3. Manual fallback file addition
  const handleAddManualFile = useCallback(() => {
    const cleaned = manualFileInput.trim();
    if (!cleaned) return;
    if (!changedFiles.includes(cleaned)) {
      setChangedFiles((prev) => [...prev, cleaned]);
    }
    setManualFileInput('');
  }, [manualFileInput, changedFiles]);

  const handleRemoveFile = (fileToRemove: string) => {
    setChangedFiles((prev) => prev.filter((f) => f !== fileToRemove));
  };

  // 4. Start Multi-Agent PR Audit
  const handleRunAudit = async () => {
    if (!repoId || changedFiles.length === 0 || loading) return;

    setLoading(true);
    setError(null);
    setResponse(null);
    setReviewerFeedback('');

    try {
      const result = await startPRReview(repoId, {
        changed_files: changedFiles,
        pr_title: prTitle.trim() || undefined,
        pr_description: prDescription.trim() || undefined,
        require_approval: requireApproval,
        max_revisions: 2,
      });
      setResponse(result);
      if (result.status === 'awaiting_approval') {
        toast.success('Audit paused at Human Approval gate. Review findings to continue.');
      } else {
        toast.success('Multi-Agent PR Audit completed.');
      }
    } catch (err: unknown) {
      const axiosErr = err as { response?: { data?: { error?: string } } };
      const msg = axiosErr?.response?.data?.error || 'Failed to execute PR audit. Please try again.';
      setError(msg);
      toast.error(msg);
    } finally {
      setLoading(false);
    }
  };

  // 5. Resume HITL Gate (Approve or Reject)
  const handleResumeDecision = async (decision: 'approve' | 'reject') => {
    if (!repoId || !response?.thread_id || resuming) return;

    setResuming(true);
    setError(null);

    try {
      const resumed = await resumePRReview(repoId, {
        thread_id: response.thread_id,
        decision,
        feedback: reviewerFeedback.trim() || undefined,
      });
      setResponse(resumed);
      if (decision === 'approve') {
        toast.success('PR approved and final report generated.');
      } else {
        toast('PR rejected and decision recorded in final report.', { icon: '🛡️' });
      }
    } catch (err: unknown) {
      const axiosErr = err as { response?: { data?: { error?: string } } };
      const msg = axiosErr?.response?.data?.error || 'Failed to submit review decision.';
      setError(msg);
      toast.error(msg);
    } finally {
      setResuming(false);
    }
  };

  // 6. Copy / Download Final Markdown Report
  const handleCopyMarkdown = () => {
    if (!response?.final_report) return;
    navigator.clipboard.writeText(response.final_report);
    setCopiedReport(true);
    toast.success('Final report copied as Markdown');
    setTimeout(() => setCopiedReport(false), 2000);
  };

  const handleDownloadMarkdown = () => {
    if (!response?.final_report) return;
    const blob = new Blob([response.final_report], { type: 'text/markdown;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `pr-review-${repository?.name || repoId}-${response.thread_id.slice(-8)}.md`;
    a.click();
    URL.revokeObjectURL(url);
  };

  // 7. Derived Pipeline & Trace Metrics
  const executedNodeCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    (response?.agent_trace || []).forEach((entry) => {
      counts[entry.node] = (counts[entry.node] || 0) + 1;
    });
    return counts;
  }, [response]);

  const hasRetryLoop = useMemo(() => {
    return (
      (executedNodeCounts.security_reviewer_node || 0) > 1 ||
      (response?.revision_count || 0) > 1
    );
  }, [executedNodeCounts, response]);

  const totalDurationMs = useMemo(() => {
    return (response?.agent_trace || []).reduce((acc, item) => acc + (item.duration_ms || 0), 0);
  }, [response]);

  const getStageStatus = (nodeName: string): 'pending' | 'active' | 'done' | 'rejected' => {
    if (loading) {
      if (nodeName === 'diff_impact_node') return 'active';
      return 'pending';
    }
    if (!response) return 'pending';

    if (response.status === 'awaiting_approval') {
      if (nodeName === 'human_approval_node') return 'active';
      if (nodeName === 'finalize_report_node') return 'pending';
      if ((executedNodeCounts[nodeName] || 0) > 0) return 'done';
      return 'pending';
    }

    if (response.status === 'rejected' && nodeName === 'human_approval_node') {
      return 'rejected';
    }

    if ((executedNodeCounts[nodeName] || 0) > 0) return 'done';
    return 'pending';
  };

  const impactSummary = response?.impact_report?.summary || {};
  const convergenceHubs = response?.impact_report?.convergence_hubs || [];

  return (
    <DashboardLayout>
      <Box sx={{ maxWidth: 1440, mx: 'auto', px: { xs: 2, md: 3 }, py: 3 }}>
        {/* ─── Top Header ─────────────────────────────────────────────────────── */}
        <Box
          sx={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            flexWrap: 'wrap',
            gap: 2,
            mb: 3,
          }}
        >
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
            <Tooltip title="Back to repository overview">
              <IconButton
                size="small"
                onClick={() => navigate(`/repository/${id}`)}
                sx={{
                  color: '#94a3b8',
                  border: '1px solid rgba(255, 255, 255, 0.08)',
                  borderRadius: '8px',
                  p: 0.8,
                  '&:hover': { color: '#ffd21f', borderColor: 'rgba(255, 210, 31, 0.3)' },
                }}
              >
                <ArrowBackIcon sx={{ fontSize: '1.1rem' }} />
              </IconButton>
            </Tooltip>

            <Box
              sx={{
                width: 42,
                height: 42,
                borderRadius: '11px',
                background: 'rgba(255, 210, 31, 0.12)',
                border: '1px solid rgba(255, 210, 31, 0.35)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                color: '#ffd21f',
              }}
            >
              <ShieldOutlinedIcon sx={{ fontSize: '1.4rem' }} />
            </Box>

            <Box>
              <Typography sx={{ fontWeight: 800, fontSize: '1.35rem', color: '#ffffff', lineHeight: 1.2 }}>
                PR Review & Security Audit
              </Typography>
              <Typography sx={{ fontSize: '0.82rem', color: '#94a3b8', mt: 0.2 }}>
                3-agent LangGraph audit with blast radius analysis, citation verification & HITL approval
              </Typography>
            </Box>
          </Box>

          {repository && (
            <Box
              sx={{
                display: 'flex',
                alignItems: 'center',
                gap: 1.2,
                px: 1.5,
                py: 0.7,
                borderRadius: '10px',
                background: 'rgba(17, 18, 24, 0.9)',
                border: '1px solid rgba(255, 255, 255, 0.08)',
              }}
            >
              <GitHubIcon sx={{ fontSize: '1rem', color: '#94a3b8' }} />
              <Typography sx={{ fontSize: '0.8rem', fontWeight: 700, color: '#e2e8f0' }}>
                {repository.owner}/{repository.name}
              </Typography>
            </Box>
          )}
        </Box>

        {/* ─── Main Two-Column Layout ─────────────────────────────────────────── */}
        <Box
          sx={{
            display: 'grid',
            gridTemplateColumns: { xs: '1fr', lg: '430px 1fr' },
            gap: 3,
            alignItems: 'start',
          }}
        >
          {/* ── LEFT PANE: Configuration & Multi-Agent Pipeline Trace ────────── */}
          <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2.5 }}>
            {/* 1. Input & Configuration Panel */}
            <Card
              sx={{
                p: 2.5,
                background: '#111218',
                border: '1px solid rgba(255, 255, 255, 0.08)',
                borderRadius: '14px',
                boxShadow: '0 8px 30px rgba(0, 0, 0, 0.4)',
              }}
            >
              <Typography sx={{ fontSize: '0.72rem', fontWeight: 800, color: '#ffd21f', letterSpacing: '0.06em', mb: 1.8 }}>
                PR CHANGESET & AUDIT CONFIG
              </Typography>

              {/* Multi-Select File Picker */}
              <Typography sx={{ fontSize: '0.78rem', fontWeight: 600, color: '#cbd5e1', mb: 0.8 }}>
                Changed Files ({changedFiles.length})
              </Typography>

              <Autocomplete
                multiple
                options={availableFiles}
                value={changedFiles}
                onChange={(_, newValue) => setChangedFiles(newValue)}
                loading={loadingFiles}
                filterSelectedOptions
                renderValue={() => null}
                renderInput={(params) => (
                  <TextField
                    {...params}
                    placeholder={loadingFiles ? 'Loading repository files...' : 'Search repository files...'}
                    size="small"
                    sx={{
                      '& .MuiOutlinedInput-root': {
                        backgroundColor: '#0c0d12',
                        borderRadius: '10px',
                        fontSize: '0.82rem',
                        fontFamily: 'monospace',
                        color: '#ffffff',
                        '& fieldset': { borderColor: 'rgba(255, 255, 255, 0.12)' },
                        '&:hover fieldset': { borderColor: 'rgba(255, 210, 31, 0.45)' },
                        '&.Mui-focused fieldset': { borderColor: '#ffd21f' },
                      },
                    }}
                  />
                )}
              />

              {/* Fallback Manual Path Input */}
              <Box sx={{ display: 'flex', gap: 1, mt: 1.2 }}>
                <TextField
                  size="small"
                  fullWidth
                  value={manualFileInput}
                  onChange={(e) => setManualFileInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault();
                      handleAddManualFile();
                    }
                  }}
                  placeholder="Or add repo-relative path, e.g. api/views.py"
                  sx={{
                    '& .MuiOutlinedInput-root': {
                      backgroundColor: '#0c0d12',
                      borderRadius: '8px',
                      fontSize: '0.78rem',
                      fontFamily: 'monospace',
                      color: '#e2e8f0',
                      '& fieldset': { borderColor: 'rgba(255, 255, 255, 0.08)' },
                      '&:hover fieldset': { borderColor: 'rgba(255, 210, 31, 0.35)' },
                      '&.Mui-focused fieldset': { borderColor: '#ffd21f' },
                    },
                  }}
                />
                <Button
                  variant="outlined"
                  size="small"
                  onClick={handleAddManualFile}
                  disabled={!manualFileInput.trim()}
                  startIcon={<AddIcon sx={{ fontSize: '0.95rem' }} />}
                  sx={{
                    borderRadius: '8px',
                    borderColor: 'rgba(56, 189, 248, 0.35)',
                    color: '#38bdf8',
                    px: 1.5,
                    flexShrink: 0,
                    '&:hover': {
                      borderColor: '#38bdf8',
                      background: 'rgba(56, 189, 248, 0.08)',
                    },
                  }}
                >
                  Add
                </Button>
              </Box>

              {/* Selected File Chips */}
              {changedFiles.length > 0 && (
                <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.7, mt: 1.5 }}>
                  {changedFiles.map((file) => (
                    <Chip
                      key={file}
                      label={file}
                      size="small"
                      onDelete={() => handleRemoveFile(file)}
                      icon={<InsertDriveFileOutlinedIcon sx={{ fontSize: '0.85rem !important', color: '#ffd21f !important' }} />}
                      sx={{
                        background: 'rgba(255, 210, 31, 0.08)',
                        border: '1px solid rgba(255, 210, 31, 0.3)',
                        color: '#f8fafc',
                        fontFamily: 'monospace',
                        fontSize: '0.72rem',
                        '& .MuiChip-deleteIcon': {
                          color: '#94a3b8',
                          '&:hover': { color: '#ef4444' },
                        },
                      }}
                    />
                  ))}
                </Box>
              )}

              {/* Optional PR Title & Description */}
              <TextField
                label="PR Title (optional)"
                size="small"
                fullWidth
                value={prTitle}
                onChange={(e) => setPrTitle(e.target.value)}
                placeholder="e.g. Harden JWT token verification"
                sx={{
                  mt: 2,
                  '& .MuiInputLabel-root': { color: '#94a3b8', fontSize: '0.82rem' },
                  '& .MuiInputLabel-root.Mui-focused': { color: '#ffd21f' },
                  '& .MuiOutlinedInput-root': {
                    backgroundColor: '#0c0d12',
                    borderRadius: '10px',
                    fontSize: '0.85rem',
                    color: '#ffffff',
                    '& fieldset': { borderColor: 'rgba(255, 255, 255, 0.1)' },
                    '&:hover fieldset': { borderColor: 'rgba(255, 210, 31, 0.35)' },
                    '&.Mui-focused fieldset': { borderColor: '#ffd21f' },
                  },
                }}
              />

              <TextField
                label="PR Description (optional)"
                size="small"
                fullWidth
                multiline
                minRows={2}
                maxRows={4}
                value={prDescription}
                onChange={(e) => setPrDescription(e.target.value)}
                placeholder="Summarize the intent of this pull request..."
                sx={{
                  mt: 1.5,
                  '& .MuiInputLabel-root': { color: '#94a3b8', fontSize: '0.82rem' },
                  '& .MuiInputLabel-root.Mui-focused': { color: '#ffd21f' },
                  '& .MuiOutlinedInput-root': {
                    backgroundColor: '#0c0d12',
                    borderRadius: '10px',
                    fontSize: '0.82rem',
                    color: '#ffffff',
                    '& fieldset': { borderColor: 'rgba(255, 255, 255, 0.1)' },
                    '&:hover fieldset': { borderColor: 'rgba(255, 210, 31, 0.35)' },
                    '&.Mui-focused fieldset': { borderColor: '#ffd21f' },
                  },
                }}
              />

              {/* HITL Toggle Switch */}
              <Box
                sx={{
                  mt: 1.8,
                  px: 1.5,
                  py: 1,
                  borderRadius: '10px',
                  background: 'rgba(255, 255, 255, 0.02)',
                  border: '1px solid rgba(255, 255, 255, 0.06)',
                }}
              >
                <FormControlLabel
                  control={
                    <Switch
                      checked={requireApproval}
                      onChange={(e) => setRequireApproval(e.target.checked)}
                      sx={{
                        '& .MuiSwitch-switchBase.Mui-checked': { color: '#ffd21f' },
                        '& .MuiSwitch-switchBase.Mui-checked + .MuiSwitch-track': {
                          backgroundColor: '#ffd21f',
                        },
                      }}
                    />
                  }
                  label={
                    <Box>
                      <Typography sx={{ fontSize: '0.82rem', fontWeight: 700, color: '#ffffff' }}>
                        Require Human Approval (HITL)
                      </Typography>
                      <Typography sx={{ fontSize: '0.7rem', color: '#94a3b8' }}>
                        Pause graph execution before finalizing so a reviewer can approve or reject
                      </Typography>
                    </Box>
                  }
                  sx={{ m: 0, width: '100%' }}
                />
              </Box>

              {/* Run Multi-Agent PR Audit Button */}
              <Button
                variant="contained"
                fullWidth
                disabled={loading || resuming || changedFiles.length === 0}
                onClick={handleRunAudit}
                startIcon={loading ? <CircularProgress size={16} color="inherit" /> : <PlayArrowIcon />}
                sx={{
                  mt: 2,
                  py: 1.15,
                  borderRadius: '10px',
                  background: '#ffd21f',
                  color: '#050505',
                  fontWeight: 800,
                  fontSize: '0.9rem',
                  textTransform: 'none',
                  '&:hover': { background: '#ffe033' },
                  '&.Mui-disabled': { background: '#262626', color: '#64748b' },
                }}
              >
                {loading ? 'Running 3-Agent Audit...' : 'Run Multi-Agent PR Audit'}
              </Button>
            </Card>

            {/* 2. Multi-Agent Pipeline Progress & Trace Panel */}
            <Card
              sx={{
                p: 2.5,
                background: '#111218',
                border: '1px solid rgba(255, 255, 255, 0.08)',
                borderRadius: '14px',
              }}
            >
              <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mb: 2 }}>
                <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                  <LayersIcon sx={{ fontSize: '1.1rem', color: '#38bdf8' }} />
                  <Typography sx={{ fontSize: '0.85rem', fontWeight: 800, color: '#ffffff' }}>
                    Multi-Agent Pipeline
                  </Typography>
                </Box>
                {response && (
                  <Chip
                    icon={<AccessTimeIcon sx={{ fontSize: '0.8rem !important', color: '#38bdf8 !important' }} />}
                    label={`${totalDurationMs}ms`}
                    size="small"
                    sx={{
                      background: 'rgba(56, 189, 248, 0.08)',
                      border: '1px solid rgba(56, 189, 248, 0.25)',
                      color: '#7dd3fc',
                      fontSize: '0.7rem',
                      fontWeight: 700,
                    }}
                  />
                )}
              </Box>

              {/* Visual Pipeline Stepper */}
              <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1 }}>
                {PIPELINE_STAGES.map((stage, idx) => {
                  const st = getStageStatus(stage.node);
                  const runs = executedNodeCounts[stage.node] || 0;
                  const borderColor =
                    st === 'active'
                      ? 'rgba(255, 210, 31, 0.65)'
                      : st === 'done'
                      ? 'rgba(16, 185, 129, 0.35)'
                      : st === 'rejected'
                      ? 'rgba(239, 68, 68, 0.45)'
                      : 'rgba(255, 255, 255, 0.06)';
                  const bgColor =
                    st === 'active'
                      ? 'rgba(255, 210, 31, 0.08)'
                      : st === 'done'
                      ? 'rgba(16, 185, 129, 0.06)'
                      : st === 'rejected'
                      ? 'rgba(239, 68, 68, 0.08)'
                      : 'rgba(255, 255, 255, 0.02)';
                  const accentColor =
                    st === 'active'
                      ? '#ffd21f'
                      : st === 'done'
                      ? '#10b981'
                      : st === 'rejected'
                      ? '#f87171'
                      : '#64748b';

                  return (
                    <Box
                      key={stage.node}
                      sx={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        px: 1.5,
                        py: 1,
                        borderRadius: '10px',
                        background: bgColor,
                        border: `1px solid ${borderColor}`,
                      }}
                    >
                      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.2 }}>
                        <Box
                          sx={{
                            width: 28,
                            height: 28,
                            borderRadius: '8px',
                            background: 'rgba(9, 9, 13, 0.7)',
                            border: `1px solid ${borderColor}`,
                            color: accentColor,
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'center',
                          }}
                        >
                          {stage.icon}
                        </Box>
                        <Box>
                          <Typography sx={{ fontSize: '0.8rem', fontWeight: 700, color: '#f8fafc', lineHeight: 1.2 }}>
                            {idx + 1}. {stage.label}
                          </Typography>
                          <Typography sx={{ fontSize: '0.68rem', color: '#94a3b8' }}>
                            {stage.subtitle}
                          </Typography>
                        </Box>
                      </Box>

                      <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.7 }}>
                        {runs > 1 && (
                          <Chip
                            icon={<LoopIcon sx={{ fontSize: '0.75rem !important', color: '#fbbf24 !important' }} />}
                            label={`${runs}x`}
                            size="small"
                            sx={{
                              height: 20,
                              background: 'rgba(245, 158, 11, 0.14)',
                              color: '#fbbf24',
                              fontSize: '0.65rem',
                              fontWeight: 800,
                            }}
                          />
                        )}
                        <Typography
                          sx={{
                            fontSize: '0.66rem',
                            fontWeight: 800,
                            textTransform: 'uppercase',
                            color: accentColor,
                          }}
                        >
                          {st === 'active'
                            ? response?.status === 'awaiting_approval'
                              ? 'PAUSED'
                              : 'RUNNING'
                            : st === 'done'
                            ? 'DONE'
                            : st === 'rejected'
                            ? 'REJECTED'
                            : 'PENDING'}
                        </Typography>
                      </Box>
                    </Box>
                  );
                })}
              </Box>

              {/* Self-Correction Loop Indicator */}
              {hasRetryLoop && (
                <Box
                  sx={{
                    mt: 1.5,
                    px: 1.4,
                    py: 1,
                    borderRadius: '10px',
                    background: 'rgba(245, 158, 11, 0.1)',
                    border: '1px solid rgba(245, 158, 11, 0.35)',
                    display: 'flex',
                    alignItems: 'center',
                    gap: 1,
                  }}
                >
                  <LoopIcon sx={{ color: '#fbbf24', fontSize: '1.1rem' }} />
                  <Typography sx={{ fontSize: '0.74rem', color: '#fde68a', fontWeight: 600 }}>
                    Verifier triggered a self-correction loop back to Security Reviewer ({response?.revision_count || 2} revisions).
                  </Typography>
                </Box>
              )}

              {/* Collapsible Agent Trace Entries */}
              {response?.agent_trace && response.agent_trace.length > 0 && (
                <Box sx={{ mt: 2, pt: 1.8, borderTop: '1px solid rgba(255, 255, 255, 0.08)' }}>
                  <Box
                    onClick={() => setTraceExpanded((prev) => !prev)}
                    sx={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      cursor: 'pointer',
                      mb: traceExpanded ? 1.2 : 0,
                    }}
                  >
                    <Typography sx={{ fontSize: '0.72rem', fontWeight: 800, color: '#94a3b8', letterSpacing: '0.05em' }}>
                      AGENT EXECUTION TRACE ({response.agent_trace.length} STEPS)
                    </Typography>
                    <IconButton size="small" sx={{ color: '#94a3b8', p: 0.2 }}>
                      {traceExpanded ? <ExpandLessIcon fontSize="small" /> : <ExpandMoreIcon fontSize="small" />}
                    </IconButton>
                  </Box>

                  <Collapse in={traceExpanded}>
                    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1 }}>
                      {response.agent_trace.map((entry: AgentTraceEntry, idx: number) => (
                        <Box
                          key={`${entry.node}-${idx}`}
                          sx={{
                            p: 1.2,
                            borderRadius: '8px',
                            background: '#0c0d12',
                            border: '1px solid rgba(255, 255, 255, 0.06)',
                          }}
                        >
                          <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 1 }}>
                            <Typography sx={{ fontSize: '0.75rem', fontWeight: 800, color: '#ffd21f' }}>
                              #{entry.step} • {entry.agent}
                            </Typography>
                            <Typography sx={{ fontSize: '0.68rem', fontFamily: 'monospace', color: '#64748b' }}>
                              {entry.duration_ms}ms
                            </Typography>
                          </Box>
                          <Typography sx={{ fontSize: '0.73rem', color: '#cbd5e1', mt: 0.4, lineHeight: 1.45 }}>
                            {entry.summary}
                          </Typography>
                        </Box>
                      ))}
                    </Box>
                  </Collapse>
                </Box>
              )}
            </Card>
          </Box>

          {/* ── RIGHT PANE: HITL Gate, Findings, Blast Radius, Citations & Report ─ */}
          <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2.5 }}>
            {error && (
              <Alert
                severity="error"
                onClose={() => setError(null)}
                sx={{
                  background: 'rgba(239, 68, 68, 0.1)',
                  color: '#fca5a5',
                  border: '1px solid rgba(239, 68, 68, 0.3)',
                  borderRadius: '12px',
                }}
              >
                {error}
              </Alert>
            )}

            {loading ? (
              <Card
                sx={{
                  p: 6,
                  background: '#111218',
                  border: '1px solid rgba(255, 210, 31, 0.25)',
                  borderRadius: '14px',
                  display: 'flex',
                  flexDirection: 'column',
                  alignItems: 'center',
                  justifyContent: 'center',
                  minHeight: 360,
                  gap: 2,
                }}
              >
                <CircularProgress size={36} sx={{ color: '#ffd21f' }} />
                <Typography sx={{ fontSize: '1rem', fontWeight: 700, color: '#ffffff' }}>
                  Executing Multi-Agent LangGraph Workflow...
                </Typography>
                <Typography sx={{ fontSize: '0.82rem', color: '#94a3b8', textAlign: 'center', maxWidth: 420 }}>
                  Running Diff & Impact analysis, AST symbol inspection, Security review, and Citation verification.
                </Typography>
              </Card>
            ) : !response ? (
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
                  minHeight: 420,
                }}
              >
                <Box
                  sx={{
                    width: 56,
                    height: 56,
                    borderRadius: '14px',
                    background: 'linear-gradient(135deg, #181824 0%, #0d0d12 100%)',
                    border: '1px solid rgba(255, 210, 31, 0.35)',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    mb: 2.5,
                  }}
                >
                  <ShieldOutlinedIcon sx={{ fontSize: 28, color: '#ffd21f' }} />
                </Box>
                <Typography sx={{ fontSize: '1.05rem', fontWeight: 700, color: '#ffffff', mb: 0.8 }}>
                  Ready for Multi-Agent PR Audit
                </Typography>
                <Typography sx={{ fontSize: '0.82rem', color: '#94a3b8', maxWidth: 460, lineHeight: 1.6 }}>
                  Select one or more changed files on the left and click <strong>Run Multi-Agent PR Audit</strong>.
                  With Human-in-the-Loop enabled, the workflow pauses after citation verification so you can inspect
                  findings and approve or reject before generating the final report.
                </Typography>
              </Card>
            ) : (
              <>
                {/* 1. Human-in-the-Loop (HITL) Approval Banner */}
                {response.status === 'awaiting_approval' && (
                  <Card
                    sx={{
                      p: 3,
                      background: 'linear-gradient(135deg, rgba(255, 210, 31, 0.1) 0%, rgba(17, 18, 24, 0.98) 65%)',
                      border: '1.5px solid rgba(255, 210, 31, 0.55)',
                      borderRadius: '14px',
                      boxShadow: '0 8px 32px rgba(255, 210, 31, 0.12)',
                    }}
                  >
                    <Box
                      sx={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        flexWrap: 'wrap',
                        gap: 1.5,
                        mb: 2,
                      }}
                    >
                      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.2 }}>
                        <GavelOutlinedIcon sx={{ color: '#ffd21f', fontSize: '1.5rem' }} />
                        <Box>
                          <Typography sx={{ fontSize: '1rem', fontWeight: 800, color: '#ffffff' }}>
                            Human-in-the-Loop Approval Required
                          </Typography>
                          <Typography sx={{ fontSize: '0.76rem', color: '#cbd5e1' }}>
                            Graph execution is paused at checkpoint{' '}
                            <code style={{ color: '#ffd21f' }}>{response.thread_id}</code>
                          </Typography>
                        </Box>
                      </Box>

                      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
                        <Chip
                          label={`RISK: ${getSeverityStyle(response.overall_risk).label}`}
                          size="small"
                          sx={{
                            background: getSeverityStyle(response.overall_risk).bg,
                            color: getSeverityStyle(response.overall_risk).color,
                            border: `1px solid ${getSeverityStyle(response.overall_risk).border}`,
                            fontWeight: 800,
                            fontSize: '0.72rem',
                          }}
                        />
                        <Chip
                          icon={
                            response.is_verified ? (
                              <CheckCircleOutlineOutlinedIcon sx={{ fontSize: '0.9rem !important', color: '#10b981 !important' }} />
                            ) : (
                              <WarningAmberOutlinedIcon sx={{ fontSize: '0.9rem !important', color: '#fbbf24 !important' }} />
                            )
                          }
                          label={response.is_verified ? 'CITATIONS VERIFIED' : 'UNVERIFIED'}
                          size="small"
                          sx={{
                            background: response.is_verified ? 'rgba(16, 185, 129, 0.12)' : 'rgba(245, 158, 11, 0.12)',
                            color: response.is_verified ? '#10b981' : '#fbbf24',
                            border: `1px solid ${
                              response.is_verified ? 'rgba(16, 185, 129, 0.35)' : 'rgba(245, 158, 11, 0.35)'
                            }`,
                            fontWeight: 800,
                            fontSize: '0.7rem',
                          }}
                        />
                      </Box>
                    </Box>

                    <TextField
                      label="Reviewer Feedback (optional)"
                      fullWidth
                      multiline
                      minRows={2}
                      maxRows={4}
                      value={reviewerFeedback}
                      onChange={(e) => setReviewerFeedback(e.target.value)}
                      placeholder="Add notes, conditions for merge, or rejection rationale..."
                      sx={{
                        mb: 2,
                        '& .MuiInputLabel-root': { color: '#94a3b8', fontSize: '0.82rem' },
                        '& .MuiInputLabel-root.Mui-focused': { color: '#ffd21f' },
                        '& .MuiOutlinedInput-root': {
                          backgroundColor: '#0c0d12',
                          borderRadius: '10px',
                          color: '#ffffff',
                          fontSize: '0.85rem',
                          '& fieldset': { borderColor: 'rgba(255, 255, 255, 0.14)' },
                          '&:hover fieldset': { borderColor: 'rgba(255, 210, 31, 0.45)' },
                          '&.Mui-focused fieldset': { borderColor: '#ffd21f' },
                        },
                      }}
                    />

                    <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, flexWrap: 'wrap' }}>
                      <Button
                        variant="contained"
                        disabled={resuming}
                        onClick={() => handleResumeDecision('approve')}
                        startIcon={
                          resuming ? <CircularProgress size={16} color="inherit" /> : <CheckCircleOutlineOutlinedIcon />
                        }
                        sx={{
                          background: '#10b981',
                          color: '#052e16',
                          fontWeight: 800,
                          px: 2.5,
                          py: 1,
                          borderRadius: '10px',
                          textTransform: 'none',
                          '&:hover': { background: '#34d399' },
                        }}
                      >
                        Approve & Finalize Report
                      </Button>

                      <Button
                        variant="outlined"
                        disabled={resuming}
                        onClick={() => handleResumeDecision('reject')}
                        startIcon={<CancelOutlinedIcon />}
                        sx={{
                          borderColor: 'rgba(239, 68, 68, 0.5)',
                          color: '#f87171',
                          fontWeight: 700,
                          px: 2.5,
                          py: 1,
                          borderRadius: '10px',
                          textTransform: 'none',
                          '&:hover': {
                            borderColor: '#ef4444',
                            background: 'rgba(239, 68, 68, 0.1)',
                          },
                        }}
                      >
                        Reject PR
                      </Button>
                    </Box>
                  </Card>
                )}

                {/* 2. Blast Radius, Findings & Citations Panel */}
                <Card
                  sx={{
                    p: 3,
                    background: '#111218',
                    border: '1px solid rgba(255, 255, 255, 0.08)',
                    borderRadius: '14px',
                  }}
                >
                  {/* Summary Header */}
                  <Box
                    sx={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      flexWrap: 'wrap',
                      gap: 1.5,
                      mb: 2.5,
                    }}
                  >
                    <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                      <BugReportOutlinedIcon sx={{ color: '#ffd21f', fontSize: '1.25rem' }} />
                      <Typography sx={{ fontSize: '1rem', fontWeight: 800, color: '#ffffff' }}>
                        Blast Radius & Security Findings
                      </Typography>
                    </Box>

                    <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                      <Chip
                        label={`OVERALL RISK: ${getSeverityStyle(response.overall_risk).label}`}
                        size="small"
                        sx={{
                          background: getSeverityStyle(response.overall_risk).bg,
                          color: getSeverityStyle(response.overall_risk).color,
                          border: `1px solid ${getSeverityStyle(response.overall_risk).border}`,
                          fontWeight: 800,
                          fontSize: '0.7rem',
                        }}
                      />
                      <Chip
                        label={response.is_verified ? 'VERIFIED' : 'UNVERIFIED'}
                        size="small"
                        sx={{
                          background: response.is_verified ? 'rgba(16, 185, 129, 0.12)' : 'rgba(245, 158, 11, 0.12)',
                          color: response.is_verified ? '#10b981' : '#fbbf24',
                          fontWeight: 800,
                          fontSize: '0.68rem',
                        }}
                      />
                    </Box>
                  </Box>

                  {/* Blast Radius Stats Grid */}
                  <Box
                    sx={{
                      display: 'grid',
                      gridTemplateColumns: { xs: 'repeat(2, 1fr)', sm: 'repeat(4, 1fr)' },
                      gap: 1.5,
                      mb: 2.5,
                    }}
                  >
                    {[
                      {
                        label: 'Changed Files',
                        value: impactSummary.target_file_count ?? changedFiles.length,
                        color: '#ffd21f',
                      },
                      {
                        label: 'Impacted Files',
                        value: impactSummary.total_affected_files ?? 0,
                        color: '#38bdf8',
                      },
                      {
                        label: 'Direct Dependents',
                        value: impactSummary.direct_dependent_count ?? 0,
                        color: '#a78bfa',
                      },
                      {
                        label: 'Convergence Hubs',
                        value: impactSummary.convergence_hub_count ?? convergenceHubs.length,
                        color: '#f472b6',
                      },
                    ].map((stat) => (
                      <Box
                        key={stat.label}
                        sx={{
                          p: 1.5,
                          borderRadius: '10px',
                          background: '#0c0d12',
                          border: '1px solid rgba(255, 255, 255, 0.06)',
                        }}
                      >
                        <Typography sx={{ fontSize: '1.25rem', fontWeight: 800, color: stat.color, lineHeight: 1.1 }}>
                          {stat.value}
                        </Typography>
                        <Typography sx={{ fontSize: '0.72rem', color: '#94a3b8', mt: 0.4 }}>
                          {stat.label}
                        </Typography>
                      </Box>
                    ))}
                  </Box>

                  {/* Convergence Hubs */}
                  {convergenceHubs.length > 0 && (
                    <Box sx={{ mb: 2.5 }}>
                      <Typography sx={{ fontSize: '0.7rem', fontWeight: 800, color: '#f472b6', letterSpacing: '0.05em', mb: 1 }}>
                        CONVERGENCE HUBS ({convergenceHubs.length})
                      </Typography>
                      <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.8 }}>
                        {convergenceHubs.map((hub) => (
                          <Chip
                            key={hub.file_path}
                            label={`${hub.file_path} (impacted by ${hub.impacted_by_count ?? hub.impacted_by?.length ?? 2})`}
                            size="small"
                            sx={{
                              background: 'rgba(236, 72, 153, 0.1)',
                              border: '1px solid rgba(236, 72, 153, 0.3)',
                              color: '#fbcfe8',
                              fontFamily: 'monospace',
                              fontSize: '0.72rem',
                            }}
                          />
                        ))}
                      </Box>
                    </Box>
                  )}

                  {/* Audit Summary */}
                  {response.audit_summary && (
                    <Box
                      sx={{
                        p: 1.6,
                        mb: 2.5,
                        borderRadius: '10px',
                        background: '#0c0d12',
                        border: '1px solid rgba(255, 255, 255, 0.06)',
                      }}
                    >
                      <Typography sx={{ fontSize: '0.7rem', fontWeight: 800, color: '#94a3b8', mb: 0.5 }}>
                        AUDIT SUMMARY
                      </Typography>
                      <Typography sx={{ fontSize: '0.84rem', color: '#e2e8f0', lineHeight: 1.55 }}>
                        {response.audit_summary}
                      </Typography>
                    </Box>
                  )}

                  {/* Findings Cards */}
                  <Typography sx={{ fontSize: '0.72rem', fontWeight: 800, color: '#ffd21f', letterSpacing: '0.05em', mb: 1.2 }}>
                    FINDINGS ({response.findings.length})
                  </Typography>

                  {response.findings.length === 0 ? (
                    <Box
                      sx={{
                        p: 2.5,
                        borderRadius: '10px',
                        background: 'rgba(16, 185, 129, 0.06)',
                        border: '1px solid rgba(16, 185, 129, 0.25)',
                        mb: 2.5,
                      }}
                    >
                      <Typography sx={{ fontSize: '0.84rem', color: '#a7f3d0', fontWeight: 600 }}>
                        No security, regression, or correctness findings reported.
                      </Typography>
                    </Box>
                  ) : (
                    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 1.5, mb: 2.5 }}>
                      {response.findings.map((finding: SecurityFinding, idx: number) => {
                        const sev = getSeverityStyle(finding.severity);
                        return (
                          <Box
                            key={`${finding.file_path}-${finding.symbol_name}-${idx}`}
                            sx={{
                              p: 2,
                              borderRadius: '12px',
                              background: '#0c0d12',
                              border: `1px solid ${sev.border}`,
                            }}
                          >
                            <Box
                              sx={{
                                display: 'flex',
                                alignItems: 'center',
                                justifyContent: 'space-between',
                                flexWrap: 'wrap',
                                gap: 1,
                                mb: 1,
                              }}
                            >
                              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
                                <Chip
                                  label={sev.label}
                                  size="small"
                                  sx={{
                                    height: 22,
                                    background: sev.bg,
                                    color: sev.color,
                                    border: `1px solid ${sev.border}`,
                                    fontWeight: 800,
                                    fontSize: '0.68rem',
                                  }}
                                />
                                <Chip
                                  label={finding.category}
                                  size="small"
                                  sx={{
                                    height: 22,
                                    background: 'rgba(255, 255, 255, 0.05)',
                                    color: '#cbd5e1',
                                    fontWeight: 700,
                                    fontSize: '0.68rem',
                                    textTransform: 'uppercase',
                                  }}
                                />
                                <Typography sx={{ fontSize: '0.92rem', fontWeight: 800, color: '#ffffff' }}>
                                  {finding.title}
                                </Typography>
                              </Box>

                              <Typography
                                sx={{
                                  fontFamily: 'monospace',
                                  fontSize: '0.75rem',
                                  color: '#ffd21f',
                                  background: 'rgba(255, 210, 31, 0.08)',
                                  px: 1,
                                  py: 0.3,
                                  borderRadius: '6px',
                                }}
                              >
                                {finding.file_path}:L{finding.start_line}-{finding.end_line}
                                {finding.symbol_name ? ` • ${finding.symbol_name}` : ''}
                              </Typography>
                            </Box>

                            <Typography sx={{ fontSize: '0.83rem', color: '#cbd5e1', lineHeight: 1.55, mb: 1.2 }}>
                              {finding.description}
                            </Typography>

                            <Box
                              sx={{
                                p: 1.2,
                                borderRadius: '8px',
                                background: 'rgba(16, 185, 129, 0.06)',
                                border: '1px solid rgba(16, 185, 129, 0.2)',
                              }}
                            >
                              <Typography sx={{ fontSize: '0.74rem', color: '#6ee7b7', fontWeight: 700 }}>
                                Recommendation: <span style={{ fontWeight: 500, color: '#d1fae5' }}>{finding.recommendation}</span>
                              </Typography>
                            </Box>
                          </Box>
                        );
                      })}
                    </Box>
                  )}

                  {/* Evidence Citations */}
                  {response.evidence_citations && response.evidence_citations.length > 0 && (
                    <Box sx={{ pt: 2, borderTop: '1px solid rgba(255, 255, 255, 0.08)' }}>
                      <Typography sx={{ fontSize: '0.7rem', fontWeight: 800, color: '#38bdf8', letterSpacing: '0.05em', mb: 1.2 }}>
                        EVIDENCE CITATIONS ({response.evidence_citations.length})
                      </Typography>
                      <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 0.8 }}>
                        {response.evidence_citations.map((cite, idx) => (
                          <CitationBadge key={idx} citation={cite} />
                        ))}
                      </Box>
                    </Box>
                  )}
                </Card>

                {/* 3. Final Markdown Report Panel */}
                {(response.status === 'completed' || response.status === 'rejected') && response.final_report && (
                  <Card
                    sx={{
                      p: 3,
                      background: '#111218',
                      border:
                        response.status === 'rejected'
                          ? '1px solid rgba(239, 68, 68, 0.35)'
                          : '1px solid rgba(16, 185, 129, 0.35)',
                      borderRadius: '14px',
                      boxShadow: '0 8px 30px rgba(0, 0, 0, 0.5)',
                    }}
                  >
                    <Box
                      sx={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        flexWrap: 'wrap',
                        gap: 1.5,
                        pb: 2,
                        mb: 2.5,
                        borderBottom: '1px solid rgba(255, 255, 255, 0.08)',
                      }}
                    >
                      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.2 }}>
                        <Chip
                          label={`STATUS: ${response.approval_status.toUpperCase()}`}
                          size="small"
                          sx={{
                            background:
                              response.status === 'rejected'
                                ? 'rgba(239, 68, 68, 0.14)'
                                : 'rgba(16, 185, 129, 0.14)',
                            color: response.status === 'rejected' ? '#f87171' : '#10b981',
                            border: `1px solid ${
                              response.status === 'rejected'
                                ? 'rgba(239, 68, 68, 0.4)'
                                : 'rgba(16, 185, 129, 0.4)'
                            }`,
                            fontWeight: 800,
                            fontSize: '0.72rem',
                          }}
                        />
                        <Typography sx={{ fontSize: '0.78rem', color: '#94a3b8', fontFamily: 'monospace' }}>
                          {response.thread_id}
                        </Typography>
                      </Box>

                      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                        <Button
                          size="small"
                          variant="outlined"
                          onClick={handleCopyMarkdown}
                          startIcon={copiedReport ? <CheckIcon fontSize="small" /> : <ContentCopyIcon fontSize="small" />}
                          sx={{
                            borderRadius: '8px',
                            borderColor: 'rgba(255, 255, 255, 0.14)',
                            color: copiedReport ? '#10b981' : '#e2e8f0',
                            fontSize: '0.76rem',
                          }}
                        >
                          {copiedReport ? 'Copied' : 'Copy Markdown'}
                        </Button>

                        <Button
                          size="small"
                          variant="outlined"
                          onClick={handleDownloadMarkdown}
                          startIcon={<DownloadIcon fontSize="small" />}
                          sx={{
                            borderRadius: '8px',
                            borderColor: 'rgba(56, 189, 248, 0.4)',
                            color: '#38bdf8',
                            fontSize: '0.76rem',
                            '&:hover': {
                              borderColor: '#38bdf8',
                              background: 'rgba(56, 189, 248, 0.08)',
                            },
                          }}
                        >
                          Download .md
                        </Button>
                      </Box>
                    </Box>

                    <Box
                      sx={{
                        color: '#e2e8f0',
                        fontSize: '0.9rem',
                        lineHeight: 1.7,
                        '& p': { margin: '8px 0' },
                        '& h1, & h2, & h3': { color: '#ffffff', marginTop: '16px', marginBottom: '8px', fontWeight: 700 },
                        '& ul, & ol': { paddingLeft: '22px', margin: '8px 0' },
                        '& li': { marginBottom: '4px' },
                        '& a': { color: '#ffd21f', textDecoration: 'none', '&:hover': { textDecoration: 'underline' } },
                      }}
                    >
                      <ReactMarkdown remarkPlugins={[remarkGfm]} components={markdownComponents}>
                        {response.final_report}
                      </ReactMarkdown>
                    </Box>
                  </Card>
                )}
              </>
            )}
          </Box>
        </Box>
      </Box>
    </DashboardLayout>
  );
};

export default PRReview;
