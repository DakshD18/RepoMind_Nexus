import React, { useState } from 'react';
import { Box, Typography, Chip, IconButton, Collapse } from '@mui/material';
import KeyboardArrowDownIcon from '@mui/icons-material/KeyboardArrowDown';
import KeyboardArrowUpIcon from '@mui/icons-material/KeyboardArrowUp';
import SearchIcon from '@mui/icons-material/Search';
import DescriptionOutlinedIcon from '@mui/icons-material/DescriptionOutlined';
import CodeIcon from '@mui/icons-material/Code';
import AccountTreeOutlinedIcon from '@mui/icons-material/AccountTreeOutlined';
import FlashOnIcon from '@mui/icons-material/FlashOn';
import LayersIcon from '@mui/icons-material/Layers';
import AccessTimeIcon from '@mui/icons-material/AccessTime';
import HealthAndSafetyOutlinedIcon from '@mui/icons-material/HealthAndSafetyOutlined';
import AutoAwesomeIcon from '@mui/icons-material/AutoAwesome';
import CheckCircleOutlineOutlinedIcon from '@mui/icons-material/CheckCircleOutlineOutlined';
import ErrorOutlineOutlinedIcon from '@mui/icons-material/ErrorOutlineOutlined';
import TimerOutlinedIcon from '@mui/icons-material/TimerOutlined';
import type { AgentTraceStep, AgentInvestigationSummary } from '../../types';

interface AgentTraceTimelineProps {
  trace?: AgentTraceStep[];
  summary?: Partial<AgentInvestigationSummary>;
  visitedFiles?: string[];
  toolsUsed?: string[];
  status?: string;
  defaultExpanded?: boolean;
}

const getToolStyle = (toolName: string) => {
  switch (toolName) {
    case 'search_repository':
      return { label: 'search_repository', color: '#38bdf8', icon: <SearchIcon sx={{ fontSize: '0.85rem' }} />, bg: 'rgba(56, 189, 248, 0.12)' };
    case 'read_file':
      return { label: 'read_file', color: '#a78bfa', icon: <DescriptionOutlinedIcon sx={{ fontSize: '0.85rem' }} />, bg: 'rgba(167, 139, 250, 0.12)' };
    case 'get_file_symbols':
      return { label: 'get_file_symbols', color: '#34d399', icon: <CodeIcon sx={{ fontSize: '0.85rem' }} />, bg: 'rgba(52, 211, 153, 0.12)' };
    case 'analyze_symbol_impact':
      return { label: 'analyze_symbol_impact', color: '#f59e0b', icon: <AccountTreeOutlinedIcon sx={{ fontSize: '0.85rem' }} />, bg: 'rgba(245, 158, 11, 0.12)' };
    case 'analyze_file_impact':
      return { label: 'analyze_file_impact', color: '#f87171', icon: <FlashOnIcon sx={{ fontSize: '0.85rem' }} />, bg: 'rgba(248, 113, 113, 0.12)' };
    case 'analyze_multi_file_impact':
      return { label: 'analyze_multi_file_impact', color: '#ec4899', icon: <LayersIcon sx={{ fontSize: '0.85rem' }} />, bg: 'rgba(236, 72, 153, 0.12)' };
    case 'get_git_history':
      return { label: 'get_git_history', color: '#60a5fa', icon: <AccessTimeIcon sx={{ fontSize: '0.85rem' }} />, bg: 'rgba(96, 165, 250, 0.12)' };
    case 'get_repository_health':
      return { label: 'get_repository_health', color: '#10b981', icon: <HealthAndSafetyOutlinedIcon sx={{ fontSize: '0.85rem' }} />, bg: 'rgba(16, 185, 129, 0.12)' };
    default:
      return { label: toolName || 'agent_tool', color: '#ffd21f', icon: <AutoAwesomeIcon sx={{ fontSize: '0.85rem' }} />, bg: 'rgba(255, 210, 31, 0.12)' };
  }
};

export const AgentTraceTimeline: React.FC<AgentTraceTimelineProps> = ({
  trace = [],
  summary,
  visitedFiles = [],
  toolsUsed = [],
  status,
  defaultExpanded = false,
}) => {
  const [isOpen, setIsOpen] = useState(defaultExpanded);
  const [expandedSteps, setExpandedSteps] = useState<Record<number, boolean>>({});

  const toggleStep = (stepNumber: number) => {
    setExpandedSteps((prev) => ({ ...prev, [stepNumber]: !prev[stepNumber] }));
  };

  if (!trace || trace.length === 0) {
    return null;
  }

  const durationMs = summary?.total_duration_ms || trace.reduce((acc, s) => acc + (s.duration_ms || 0), 0);
  const totalFiles = visitedFiles.length || summary?.total_files_visited || 0;
  const activeTools = toolsUsed.length > 0 ? toolsUsed : Array.from(new Set(trace.map((s) => s.tool_name)));

  return (
    <Box
      sx={{
        width: '100%',
        mb: 2,
        borderRadius: '12px',
        border: '1px solid rgba(255, 210, 31, 0.25)',
        background: 'rgba(10, 11, 16, 0.95)',
        overflow: 'hidden',
        boxShadow: '0 4px 20px rgba(0, 0, 0, 0.4)',
      }}
    >
      {/* ── Header Summary Bar ── */}
      <Box
        onClick={() => setIsOpen(!isOpen)}
        sx={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          px: 2,
          py: 1.2,
          background: 'rgba(255, 210, 31, 0.05)',
          cursor: 'pointer',
          userSelect: 'none',
          transition: 'background 0.15s ease',
          '&:hover': { background: 'rgba(255, 210, 31, 0.08)' },
        }}
      >
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.2, flexWrap: 'wrap' }}>
          <Box
            sx={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              width: 24,
              height: 24,
              borderRadius: '50%',
              background: '#ffd21f',
              color: '#050505',
            }}
          >
            <FlashOnIcon sx={{ fontSize: '0.9rem' }} />
          </Box>

          <Typography sx={{ fontSize: '0.82rem', fontWeight: 800, color: '#ffd21f', letterSpacing: '0.02em' }}>
            AGENT INVESTIGATION TRACE
          </Typography>

          <Chip
            size="small"
            label={`${trace.length} step${trace.length > 1 ? 's' : ''}`}
            sx={{
              height: 20,
              fontSize: '0.68rem',
              fontWeight: 700,
              background: 'rgba(255, 255, 255, 0.08)',
              color: '#e2e8f0',
            }}
          />

          {totalFiles > 0 && (
            <Chip
              size="small"
              label={`${totalFiles} file${totalFiles > 1 ? 's' : ''} inspected`}
              sx={{
                height: 20,
                fontSize: '0.68rem',
                fontWeight: 600,
                background: 'rgba(167, 139, 250, 0.12)',
                color: '#c4b5fd',
              }}
            />
          )}

          {activeTools.length > 0 && (
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5 }}>
              {activeTools.slice(0, 3).map((tool) => {
                const style = getToolStyle(tool);
                return (
                  <Chip
                    key={tool}
                    size="small"
                    label={style.label}
                    sx={{
                      height: 18,
                      fontSize: '0.62rem',
                      fontWeight: 600,
                      fontFamily: 'monospace',
                      background: style.bg,
                      color: style.color,
                      border: `1px solid ${style.color}30`,
                    }}
                  />
                );
              })}
              {activeTools.length > 3 && (
                <Typography sx={{ fontSize: '0.65rem', color: '#64748b' }}>
                  +{activeTools.length - 3}
                </Typography>
              )}
            </Box>
          )}

          {durationMs > 0 && (
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.4, color: '#64748b' }}>
              <TimerOutlinedIcon sx={{ fontSize: '0.8rem' }} />
              <Typography sx={{ fontSize: '0.7rem', fontWeight: 600 }}>
                {durationMs >= 1000 ? `${(durationMs / 1000).toFixed(2)}s` : `${durationMs}ms`}
              </Typography>
            </Box>
          )}

          {status && (
            <Chip
              size="small"
              label={status === 'completed' ? 'Verified' : status}
              sx={{
                height: 20,
                fontSize: '0.65rem',
                fontWeight: 700,
                textTransform: 'uppercase',
                background:
                  status === 'completed'
                    ? 'rgba(16, 185, 129, 0.15)'
                    : 'rgba(245, 158, 11, 0.15)',
                color: status === 'completed' ? '#34d399' : '#fbbf24',
              }}
            />
          )}
        </Box>

        <IconButton size="small" sx={{ color: '#ffd21f', p: 0.3 }}>
          {isOpen ? <KeyboardArrowUpIcon /> : <KeyboardArrowDownIcon />}
        </IconButton>
      </Box>

      {/* ── Timeline Body ── */}
      <Collapse in={isOpen}>
        <Box sx={{ p: 2, pt: 1.5, borderTop: '1px solid rgba(255, 255, 255, 0.05)' }}>
          {trace.map((step, idx) => {
            const toolStyle = getToolStyle(step.tool_name);
            const isExpanded = !!expandedSteps[step.step_number];

            return (
              <Box
                key={step.step_number || idx}
                sx={{
                  position: 'relative',
                  pl: 3.5,
                  pb: idx === trace.length - 1 ? 0.5 : 2,
                  '&::before': {
                    content: '""',
                    position: 'absolute',
                    left: 11,
                    top: 24,
                    bottom: 0,
                    width: 2,
                    background: idx === trace.length - 1 ? 'transparent' : 'rgba(255, 255, 255, 0.08)',
                  },
                }}
              >
                {/* Step Circle Indicator */}
                <Box
                  sx={{
                    position: 'absolute',
                    left: 0,
                    top: 0,
                    width: 24,
                    height: 24,
                    borderRadius: '50%',
                    background: step.is_error ? 'rgba(239, 68, 68, 0.2)' : toolStyle.bg,
                    border: `1.5px solid ${step.is_error ? '#ef4444' : toolStyle.color}`,
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                    color: step.is_error ? '#ef4444' : toolStyle.color,
                    fontSize: '0.72rem',
                    fontWeight: 800,
                  }}
                >
                  {step.is_error ? '!' : step.step_number}
                </Box>

                {/* Step Header */}
                <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', mb: 0.6 }}>
                  <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
                    <Chip
                      icon={toolStyle.icon}
                      label={toolStyle.label}
                      size="small"
                      sx={{
                        height: 22,
                        fontSize: '0.72rem',
                        fontWeight: 700,
                        fontFamily: 'monospace',
                        background: toolStyle.bg,
                        color: toolStyle.color,
                        border: `1px solid ${toolStyle.color}40`,
                        '& .MuiChip-icon': { color: toolStyle.color },
                      }}
                    />

                    {step.is_error ? (
                      <Chip
                        icon={<ErrorOutlineOutlinedIcon sx={{ fontSize: '0.8rem !important' }} />}
                        label="Error / Handled"
                        size="small"
                        sx={{
                          height: 20,
                          fontSize: '0.65rem',
                          fontWeight: 700,
                          background: 'rgba(239, 68, 68, 0.15)',
                          color: '#f87171',
                        }}
                      />
                    ) : (
                      <Chip
                        icon={<CheckCircleOutlineOutlinedIcon sx={{ fontSize: '0.75rem !important' }} />}
                        label="Observed"
                        size="small"
                        sx={{
                          height: 20,
                          fontSize: '0.65rem',
                          fontWeight: 600,
                          background: 'rgba(16, 185, 129, 0.1)',
                          color: '#34d399',
                        }}
                      />
                    )}

                    {step.duration_ms > 0 && (
                      <Typography sx={{ fontSize: '0.68rem', color: '#64748b' }}>
                        {step.duration_ms}ms
                      </Typography>
                    )}
                  </Box>

                  {/* Toggle details */}
                  <IconButton
                    size="small"
                    onClick={() => toggleStep(step.step_number)}
                    sx={{ color: '#94a3b8', p: 0.3 }}
                  >
                    {isExpanded ? (
                      <KeyboardArrowUpIcon sx={{ fontSize: '1rem' }} />
                    ) : (
                      <KeyboardArrowDownIcon sx={{ fontSize: '1rem' }} />
                    )}
                  </IconButton>
                </Box>

                {/* Model Thought Reasoning */}
                {step.thought && (
                  <Typography
                    sx={{
                      fontSize: '0.8rem',
                      color: '#cbd5e1',
                      fontStyle: 'italic',
                      lineHeight: 1.5,
                      mb: 0.8,
                    }}
                  >
                    "{step.thought}"
                  </Typography>
                )}

                {/* Key Arguments Pills Preview */}
                {step.tool_arguments && Object.keys(step.tool_arguments).length > 0 && (
                  <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.8, flexWrap: 'wrap', mb: 0.6 }}>
                    {Object.entries(step.tool_arguments).map(([k, v]) => (
                      <Box
                        key={k}
                        sx={{
                          display: 'inline-flex',
                          alignItems: 'center',
                          gap: 0.4,
                          px: 0.8,
                          py: 0.2,
                          borderRadius: '6px',
                          background: 'rgba(255, 255, 255, 0.04)',
                          border: '1px solid rgba(255, 255, 255, 0.06)',
                          fontSize: '0.7rem',
                          fontFamily: 'monospace',
                        }}
                      >
                        <span style={{ color: '#64748b' }}>{k}:</span>
                        <span style={{ color: '#ffd21f', fontWeight: 600 }}>
                          {typeof v === 'string' ? v : JSON.stringify(v)}
                        </span>
                      </Box>
                    ))}
                  </Box>
                )}

                {/* Collapsible Observation Details */}
                <Collapse in={isExpanded}>
                  <Box
                    sx={{
                      mt: 1,
                      p: 1.4,
                      borderRadius: '8px',
                      background: '#050608',
                      border: '1px solid rgba(255, 255, 255, 0.06)',
                      fontSize: '0.72rem',
                      fontFamily: 'monospace',
                      color: '#94a3b8',
                      maxHeight: '260px',
                      overflowY: 'auto',
                      whiteSpace: 'pre-wrap',
                      wordBreak: 'break-all',
                    }}
                  >
                    <Typography sx={{ fontSize: '0.68rem', color: '#64748b', mb: 0.5, fontWeight: 700 }}>
                      OBSERVATION RESULT:
                    </Typography>
                    {typeof step.observation_summary === 'object'
                      ? JSON.stringify(step.observation_summary, null, 2)
                      : String(step.observation_summary)}
                  </Box>
                </Collapse>
              </Box>
            );
          })}
        </Box>
      </Collapse>
    </Box>
  );
};
