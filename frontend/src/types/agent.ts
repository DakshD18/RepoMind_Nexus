/**
 * TypeScript Definitions for RepoMind Nexus Agentic Intelligence Hub (Phase 5).
 */

export interface AgentCitation {
  file_path: string;
  start_line: number;
  end_line: number;
  symbol_name: string;
  source_tool: string;
}

export interface AgentTraceStep {
  step_number: number;
  thought: string;
  tool_name: string;
  tool_arguments: Record<string, any>;
  observation_summary: Record<string, any>;
  is_error: boolean;
  duration_ms: number;
}

export interface AgentInvestigationSummary {
  total_steps: number;
  total_iterations: number;
  max_iterations: number;
  total_duration_ms: number;
  status: 'completed' | 'max_iterations_reached' | 'error' | string;
  total_citations: number;
  total_files_visited: number;
}

export interface AgentInvestigationResponse {
  answer: string;
  response?: string;
  session_id?: number;
  message_id?: number;
  title?: string;
  status: 'completed' | 'max_iterations_reached' | 'error' | string;
  repository_id: number;
  evidence_citations: AgentCitation[];
  sources?: AgentCitation[];
  visited_files: string[];
  tools_used: string[];
  summary: AgentInvestigationSummary;
  investigation_trace?: AgentTraceStep[];
  agent_mode?: boolean;
}

// ─── Multi-File & Symbol-Level Impact Analysis Types ─────────────────────────

export interface ConvergenceHub {
  file_path: string;
  affected_by: string[];
  affected_by_count: number;
  depth: number;
}

export interface MultiFileAffectedFile {
  file_path: string;
  min_depth: number;
  affected_by: string[];
  is_convergence_hub: boolean;
}

export interface MultiFileImpactResponse {
  target_files: string[];
  repository_id: number;
  revision: string;
  summary: {
    total_affected_files: number;
    direct_dependent_count: number;
    transitive_dependent_count: number;
    convergence_hubs_count: number;
    max_depth: number;
    total_repository_files: number;
  };
  convergence_hubs: ConvergenceHub[];
  risk_assessment: {
    level: 'LOW' | 'MEDIUM' | 'HIGH';
    score: number;
    reasons: string[];
    factors: Record<string, any>;
    is_estimate: boolean;
    disclaimer: string;
  };
  ai_advisory: {
    available: boolean;
    disclaimer: string;
    insight: string | null;
  };
  affected_files: MultiFileAffectedFile[];
}

export interface CallerScope {
  caller_file: string;
  caller_scope: string;
  call_site_line: number;
  depth: number;
  via?: string;
}

export interface SymbolImpactResponse {
  target_file: string;
  target_symbol: string;
  repository_id: number;
  revision: string;
  target_definition: {
    name: string;
    symbol_type: string;
    start_line: number;
    end_line: number;
    calls: string[];
  };
  summary: {
    total_active_callers: number;
    direct_caller_count: number;
    transitive_caller_count: number;
    passive_importers_count: number;
    max_call_depth: number;
  };
  risk_assessment: {
    level: 'LOW' | 'MEDIUM' | 'HIGH';
    score: number;
    reasons: string[];
    factors: Record<string, any>;
    is_estimate: boolean;
    disclaimer: string;
  };
  ai_advisory: {
    available: boolean;
    disclaimer: string;
    insight: string | null;
  };
  direct_callers: CallerScope[];
  transitive_callers: CallerScope[];
  passive_importers: string[];
}

// ─── Phase 6: Multi-Agent PR Review & Security Audit Types ───────────────────

export type PRSeverity = 'low' | 'medium' | 'high' | 'critical';

export interface SecurityFinding {
  severity: PRSeverity;
  category: string;
  file_path: string;
  symbol_name: string;
  start_line: number;
  end_line: number;
  title: string;
  description: string;
  recommendation: string;
}

export interface AgentTraceEntry {
  step: number;
  agent: string;
  node: string;
  summary: string;
  duration_ms: number;
}

export interface PRImpactReport {
  target_files?: string[];
  revision?: string;
  summary?: {
    target_file_count?: number;
    total_affected_files?: number;
    direct_dependent_count?: number;
    transitive_dependent_count?: number;
    convergence_hub_count?: number;
    max_depth?: number;
    total_repository_files?: number;
  };
  risk_assessment?: {
    level?: string;
    score?: number;
    reasons?: string[];
  };
  direct_dependents?: Array<{
    file_path: string;
    relationship_type?: string;
    imported_symbols?: string[];
  }>;
  transitive_dependents?: Array<{
    file_path: string;
    depth?: number;
    via?: string;
  }>;
  convergence_hubs?: Array<{
    file_path: string;
    depth?: number;
    impacted_by?: string[];
    impacted_by_count?: number;
  }>;
  cycles_detected?: string[][];
  warning?: string;
}

export interface PRReviewStartPayload {
  changed_files: string[];
  pr_title?: string;
  pr_description?: string;
  require_approval?: boolean;
  max_revisions?: number;
}

export interface PRReviewResumePayload {
  thread_id: string;
  decision: 'approve' | 'reject';
  feedback?: string;
}

export interface PRReviewResponse {
  status: 'awaiting_approval' | 'completed' | 'rejected';
  thread_id: string;
  repository_id?: number;
  overall_risk: PRSeverity;
  audit_summary?: string;
  impact_report: PRImpactReport;
  findings: SecurityFinding[];
  is_verified: boolean;
  missing_evidence?: string[];
  verifier_notes?: string;
  revision_count?: number;
  evidence_citations: AgentCitation[];
  agent_trace: AgentTraceEntry[];
  approval_status: 'pending' | 'approved' | 'rejected' | 'auto_approved' | string;
  reviewer_feedback?: string;
  final_report: string;
}

