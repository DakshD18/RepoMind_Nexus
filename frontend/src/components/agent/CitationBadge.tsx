import React, { useState } from 'react';
import { Box, Typography, Tooltip } from '@mui/material';
import SearchIcon from '@mui/icons-material/Search';
import DescriptionOutlinedIcon from '@mui/icons-material/DescriptionOutlined';
import CodeIcon from '@mui/icons-material/Code';
import AccountTreeOutlinedIcon from '@mui/icons-material/AccountTreeOutlined';
import FlashOnIcon from '@mui/icons-material/FlashOn';
import LayersIcon from '@mui/icons-material/Layers';
import AccessTimeIcon from '@mui/icons-material/AccessTime';
import HealthAndSafetyOutlinedIcon from '@mui/icons-material/HealthAndSafetyOutlined';
import AutoAwesomeIcon from '@mui/icons-material/AutoAwesome';
import CheckIcon from '@mui/icons-material/Check';
import ContentCopyIcon from '@mui/icons-material/ContentCopy';
import type { AgentCitation } from '../../types';

interface CitationBadgeProps {
  citation: AgentCitation;
  onClick?: (citation: AgentCitation) => void;
  size?: 'small' | 'medium';
}

const getToolMeta = (toolName: string) => {
  switch (toolName) {
    case 'search_repository':
      return { label: 'Search', color: '#38bdf8', bg: 'rgba(56, 189, 248, 0.12)', icon: <SearchIcon sx={{ fontSize: '0.85rem' }} /> };
    case 'read_file':
      return { label: 'Source', color: '#a78bfa', bg: 'rgba(167, 139, 250, 0.12)', icon: <DescriptionOutlinedIcon sx={{ fontSize: '0.85rem' }} /> };
    case 'get_file_symbols':
      return { label: 'Symbols', color: '#34d399', bg: 'rgba(52, 211, 153, 0.12)', icon: <CodeIcon sx={{ fontSize: '0.85rem' }} /> };
    case 'analyze_symbol_impact':
      return { label: 'Symbol Impact', color: '#f59e0b', bg: 'rgba(245, 158, 11, 0.12)', icon: <AccountTreeOutlinedIcon sx={{ fontSize: '0.85rem' }} /> };
    case 'analyze_file_impact':
      return { label: 'File Impact', color: '#f87171', bg: 'rgba(248, 113, 113, 0.12)', icon: <FlashOnIcon sx={{ fontSize: '0.85rem' }} /> };
    case 'analyze_multi_file_impact':
      return { label: 'Multi Impact', color: '#ec4899', bg: 'rgba(236, 72, 153, 0.12)', icon: <LayersIcon sx={{ fontSize: '0.85rem' }} /> };
    case 'get_git_history':
      return { label: 'Git', color: '#60a5fa', bg: 'rgba(96, 165, 250, 0.12)', icon: <AccessTimeIcon sx={{ fontSize: '0.85rem' }} /> };
    case 'get_repository_health':
      return { label: 'Health', color: '#10b981', bg: 'rgba(16, 185, 129, 0.12)', icon: <HealthAndSafetyOutlinedIcon sx={{ fontSize: '0.85rem' }} /> };
    default:
      return { label: 'Agent', color: '#ffd21f', bg: 'rgba(255, 210, 31, 0.12)', icon: <AutoAwesomeIcon sx={{ fontSize: '0.85rem' }} /> };
  }
};

export const CitationBadge: React.FC<CitationBadgeProps> = ({
  citation,
  onClick,
  size = 'medium',
}) => {
  const [copied, setCopied] = useState(false);
  const toolMeta = getToolMeta(citation.source_tool || '');

  const lineRangeStr =
    citation.start_line && citation.end_line && citation.start_line !== citation.end_line
      ? `L${citation.start_line}-${citation.end_line}`
      : citation.start_line
      ? `L${citation.start_line}`
      : '';

  const filename = citation.file_path.split('/').pop() || citation.file_path;
  const displayText = `${filename}${lineRangeStr ? `:${lineRangeStr}` : ''}${
    citation.symbol_name ? ` • ${citation.symbol_name}()` : ''
  }`;

  const handleCopy = (e: React.MouseEvent) => {
    e.stopPropagation();
    const fullText = `${citation.file_path}${lineRangeStr ? `:${lineRangeStr}` : ''}`;
    navigator.clipboard.writeText(fullText);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
    if (onClick) onClick(citation);
  };

  return (
    <Tooltip
      title={
        <Box sx={{ p: 0.5 }}>
          <Typography sx={{ fontSize: '0.75rem', fontWeight: 700, color: '#ffffff' }}>
            {citation.file_path}
          </Typography>
          {lineRangeStr && (
            <Typography sx={{ fontSize: '0.7rem', color: '#94a3b8' }}>
              Lines: {citation.start_line} to {citation.end_line}
            </Typography>
          )}
          {citation.symbol_name && (
            <Typography sx={{ fontSize: '0.7rem', color: '#ffd21f' }}>
              Symbol: {citation.symbol_name}
            </Typography>
          )}
          <Typography sx={{ fontSize: '0.65rem', color: toolMeta.color, mt: 0.5, textTransform: 'uppercase' }}>
            Tool: {citation.source_tool}
          </Typography>
          <Typography sx={{ fontSize: '0.65rem', color: '#64748b', mt: 0.2 }}>
            Click to copy path & line range
          </Typography>
        </Box>
      }
      arrow
    >
      <Box
        onClick={handleCopy}
        sx={{
          display: 'inline-flex',
          alignItems: 'center',
          gap: 0.8,
          px: size === 'small' ? 1 : 1.3,
          py: size === 'small' ? 0.3 : 0.5,
          borderRadius: '8px',
          background: 'rgba(17, 18, 24, 0.85)',
          border: '1px solid rgba(255, 255, 255, 0.1)',
          cursor: 'pointer',
          transition: 'all 0.15s ease',
          '&:hover': {
            background: 'rgba(24, 25, 34, 1)',
            borderColor: toolMeta.color,
            boxShadow: `0 0 12px ${toolMeta.bg}`,
          },
        }}
      >
        <Box sx={{ color: toolMeta.color, display: 'flex', alignItems: 'center' }}>
          {toolMeta.icon}
        </Box>

        <Typography
          sx={{
            fontFamily: 'monospace',
            fontSize: size === 'small' ? '0.72rem' : '0.78rem',
            color: '#e2e8f0',
            fontWeight: 600,
            letterSpacing: '-0.02em',
          }}
        >
          {displayText}
        </Typography>

        <Box sx={{ color: copied ? '#ffd21f' : '#64748b', display: 'flex', alignItems: 'center', ml: 0.2 }}>
          {copied ? (
            <CheckIcon sx={{ fontSize: '0.8rem' }} />
          ) : (
            <ContentCopyIcon sx={{ fontSize: '0.75rem', opacity: 0.6 }} />
          )}
        </Box>
      </Box>
    </Tooltip>
  );
};

