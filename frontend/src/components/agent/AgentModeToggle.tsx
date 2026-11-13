import React from 'react';
import { Box, Typography, Switch, Tooltip, Select, MenuItem, FormControl } from '@mui/material';
import FlashOnIcon from '@mui/icons-material/FlashOn';
import AutoAwesomeIcon from '@mui/icons-material/AutoAwesome';

interface AgentModeToggleProps {
  agentMode: boolean;
  onToggle: (enabled: boolean) => void;
  maxIterations?: number;
  onMaxIterationsChange?: (iterations: number) => void;
  compact?: boolean;
  disabled?: boolean;
}

export const AgentModeToggle: React.FC<AgentModeToggleProps> = ({
  agentMode,
  onToggle,
  maxIterations = 8,
  onMaxIterationsChange,
  compact = false,
  disabled = false,
}) => {
  return (
    <Box
      sx={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: 1.2,
        px: compact ? 1 : 1.4,
        py: compact ? 0.3 : 0.6,
        borderRadius: '10px',
        background: agentMode ? 'rgba(255, 210, 31, 0.08)' : 'rgba(255, 255, 255, 0.03)',
        border: agentMode
          ? '1px solid rgba(255, 210, 31, 0.4)'
          : '1px solid rgba(255, 255, 255, 0.08)',
        opacity: disabled ? 0.6 : 1,
        pointerEvents: disabled ? 'none' : 'auto',
        transition: 'all 0.2s ease',
      }}
    >
      <Tooltip
        title="Deep Agent Mode executes a multi-turn ReAct reasoning loop. The agent selects tools, inspects symbols, slices files, and traces blast radiuses deterministically before answering."
        arrow
      >
        <Box
          onClick={() => !disabled && onToggle(!agentMode)}
          sx={{
            display: 'flex',
            alignItems: 'center',
            gap: 0.8,
            cursor: disabled ? 'default' : 'pointer',
            userSelect: 'none',
          }}
        >
          <Box
            sx={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              width: 22,
              height: 22,
              borderRadius: '6px',
              background: agentMode ? 'rgba(255, 210, 31, 0.2)' : 'rgba(255, 255, 255, 0.05)',
              color: agentMode ? '#ffd21f' : '#64748b',
              transition: 'all 0.2s ease',
            }}
          >
            {agentMode ? (
              <FlashOnIcon sx={{ fontSize: '0.95rem' }} />
            ) : (
              <AutoAwesomeIcon sx={{ fontSize: '0.85rem' }} />
            )}
          </Box>

          <Typography
            sx={{
              fontSize: '0.78rem',
              fontWeight: agentMode ? 800 : 600,
              color: agentMode ? '#ffd21f' : '#94a3b8',
              letterSpacing: '-0.01em',
            }}
          >
            Deep Agent
          </Typography>

          <Switch
            size="small"
            checked={agentMode}
            onChange={(e) => onToggle(e.target.checked)}
            sx={{
              width: 34,
              height: 18,
              padding: 0,
              '& .MuiSwitch-switchBase': {
                padding: 0,
                margin: '2px',
                transitionDuration: '200ms',
                '&.Mui-checked': {
                  transform: 'translateX(16px)',
                  color: '#050505',
                  '& + .MuiSwitch-track': {
                    backgroundColor: '#ffd21f',
                    opacity: 1,
                    border: 0,
                  },
                },
              },
              '& .MuiSwitch-thumb': {
                boxSizing: 'border-box',
                width: 14,
                height: 14,
              },
              '& .MuiSwitch-track': {
                borderRadius: 18 / 2,
                backgroundColor: '#334155',
                opacity: 1,
              },
            }}
          />
        </Box>
      </Tooltip>

      {agentMode && onMaxIterationsChange && (
        <Tooltip title="Maximum tool execution steps allowed per investigation turn (1 to 12)." arrow>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, borderLeft: '1px solid rgba(255, 210, 31, 0.2)', pl: 1 }}>
            <Typography sx={{ fontSize: '0.68rem', color: '#64748b', fontWeight: 600 }}>
              Max:
            </Typography>
            <FormControl size="small" variant="standard">
              <Select
                value={maxIterations}
                onChange={(e) => onMaxIterationsChange(Number(e.target.value))}
                disableUnderline
                sx={{
                  color: '#ffd21f',
                  fontSize: '0.72rem',
                  fontWeight: 700,
                  '& .MuiSelect-select': { py: 0, pr: '16px !important' },
                  '& .MuiSelect-icon': { color: '#ffd21f', fontSize: '0.9rem' },
                }}
              >
                {[3, 5, 8, 10, 12].map((n) => (
                  <MenuItem key={n} value={n} sx={{ fontSize: '0.75rem', py: 0.5 }}>
                    {n} steps
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
          </Box>
        </Tooltip>
      )}
    </Box>
  );
};
