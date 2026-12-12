export type SatelliteCategory = 'iss' | 'starlink' | 'debris' | 'payload';

export type DataFreshness = 'fresh' | 'stale' | 'unknown';

export type DataSourceStatus = 'live' | 'persisted' | 'stale' | 'demonstration' | 'unavailable' | string;

export type ReferenceTimeMode = 'realtime' | 'demonstration' | string;

export interface HealthResponse {
  application: string;
  status: string;
  version: string;
}

export interface SatelliteRecord {
  imported?: boolean;
  object_type?: string | null;
  operational_status?: string | null;
  object_name: string;
  norad_cat_id: number;
  object_id: string | null;
  category: SatelliteCategory;
  epoch: string | null;
  inclination: number | null;
  eccentricity: number | null;
  ra_of_asc_node: number | null;
  arg_of_pericenter: number | null;
  mean_anomaly: number | null;
  mean_motion: number | null;
  bstar: number | null;
  retrieved_at: string;
  source_provider: string;
  source_category: string;
  freshness: DataFreshness;
  skyfield_valid: boolean;
  raw_omm: Record<string, unknown>;
}

export interface SatelliteListResponse {
  total: number;
  satellites: SatelliteRecord[];
  last_retrieved_at: string | null;
  cache_status: DataFreshness;
  data_source_status: DataSourceStatus;
  offline_mode: boolean;
  warnings: string[];
}

export interface SatelliteSummaryResponse {
  total_tracked: number;
  iss_count: number;
  starlink_count: number;
  debris_count: number;
  last_retrieved_at: string | null;
  data_source_status: DataSourceStatus;
  offline_mode: boolean;
  warnings: string[];
}

export interface CartesianPosition {
  x_km: number;
  y_km: number;
  z_km: number;
}

export interface CartesianVelocity {
  vx_km_s: number;
  vy_km_s: number;
  vz_km_s: number;
  speed_km_s: number;
}

export interface GeographicPosition {
  latitude_deg: number;
  longitude_deg: number;
  altitude_km: number;
}

export interface PropagationWarning {
  norad_cat_id: number | null;
  object_name: string | null;
  timestamp_utc: string | null;
  reason: string;
}

export interface OrbitalPosition {
  object_name: string;
  norad_cat_id: number;
  category: SatelliteCategory;
  source_category: string;
  calculation_timestamp_utc: string;
  orbital_epoch: string | null;
  retrieved_at: string;
  orbital_element_age_seconds: number | null;
  freshness: DataFreshness;
  position: CartesianPosition;
  velocity: CartesianVelocity;
  geographic: GeographicPosition;
}

export interface OrbitPositionsResponse {
  calculation_timestamp_utc: string;
  coordinate_frame: string;
  geographic_datum: string;
  propagation_model: string;
  total_available: number;
  selected_count: number;
  successful_count: number;
  failed_count: number;
  positions: OrbitalPosition[];
  cache_status: DataFreshness;
  data_source_status: DataSourceStatus;
  offline_mode: boolean;
  reference_time_mode: ReferenceTimeMode;
  warnings: string[];
  propagation_failures: PropagationWarning[];
}

export interface SingleOrbitPositionResponse {
  object_name: string;
  norad_cat_id: number;
  category: SatelliteCategory;
  source_category: string;
  calculation_timestamp_utc: string;
  orbital_epoch: string | null;
  retrieved_at: string;
  orbital_element_age_seconds: number | null;
  freshness: DataFreshness;
  coordinate_frame: string;
  geographic_datum: string;
  propagation_model: string;
  position: CartesianPosition;
  velocity: CartesianVelocity;
  geographic: GeographicPosition;
  data_source_status: DataSourceStatus;
  offline_mode: boolean;
  reference_time_mode: ReferenceTimeMode;
  warnings: string[];
}

export interface TrajectorySample {
  timestamp_utc: string;
  position: CartesianPosition;
  velocity: CartesianVelocity;
  geographic: GeographicPosition;
}

export interface FailedTrajectorySample {
  timestamp_utc: string;
  reason: string;
}

export interface OrbitPredictionResponse {
  object_name: string;
  norad_cat_id: number;
  category: SatelliteCategory;
  source_category: string;
  start_time_utc: string;
  end_time_utc: string;
  duration_hours: number;
  step_seconds: number;
  requested_samples: number;
  successful_samples: number;
  failed_samples: number;
  coordinate_frame: string;
  geographic_datum: string;
  propagation_model: string;
  orbital_epoch: string | null;
  retrieved_at: string;
  orbital_element_age_seconds: number | null;
  freshness: DataFreshness;
  trajectory: TrajectorySample[];
  failed_samples_detail: FailedTrajectorySample[];
  data_source_status: DataSourceStatus;
  offline_mode: boolean;
  reference_time_mode: ReferenceTimeMode;
  warnings: string[];
}

export interface ReadinessResponse {
  status: string;
  version: string;
  total_tracked: number;
  data_source_status: DataSourceStatus;
  offline_mode: boolean;
  session_store_initialized: boolean;
}

export interface AIStatusResponse {
  llm: {
    enabled: boolean;
    config_valid?: boolean;
    config_error?: string | null;
    provider: string;
    model_id?: string;
    model?: string;
    base_url?: string | null;
    api_key_configured?: boolean;
    initialized?: boolean;
    shutting_down?: boolean;
    provider_reachable?: boolean | null;
    model_available?: boolean | null;
    capabilities?: string[];
    active_requests?: number;
    queued_requests?: number;
    max_concurrent?: number;
    max_queued?: number;
    warnings?: string[];
  };
  active_sessions: number;
  estimated_session_memory_bytes: number;
  session_store_initialized: boolean;
}

export interface ConjunctionSelectionContext {
  eventId: string | null;
  primaryNoradId: number | null;
  secondaryNoradId: number | null;
  tcaUtc: string | null;
  datasetId: string | null;
}

export interface ManeuverContextLink {
  resultId: string | null;
  conjunctionEventId: string | null;
  datasetId: string | null;
}

export interface FlightDirectorContext {
  sessionId: string | null;
  contextVersion: number | null;
}

export type ScreeningMode = 'satellites_vs_debris' | 'satellites_vs_satellites' | 'single_vs_all' | 'all_pairs';
export type ScreeningCompleteness = 'complete' | 'partial' | 'failed';
export type RiskLevel = 'LOW' | 'MODERATE' | 'HIGH' | 'CRITICAL';
export type DataConfidenceLevel = 'HIGH' | 'MEDIUM' | 'LOW' | 'INSUFFICIENT';

export interface ConjunctionObjectState {
  object_name: string;
  norad_cat_id: number;
  category: SatelliteCategory;
  orbital_epoch_utc: string | null;
  retrieved_at_utc: string;
  position_gcrs_km: CartesianPosition;
  velocity_gcrs_km_s: CartesianVelocity;
  orbital_element_age_at_tca_seconds: number | null;
  freshness: DataFreshness;
  data_source_status: DataSourceStatus;
}

export interface ConjunctionEvent {
  event_id: string;
  dataset_id: string;
  tca_utc: string;
  minimum_separation_km: number;
  relative_speed_km_s: number;
  relative_position_gcrs_km: CartesianPosition;
  relative_velocity_gcrs_km_s: CartesianVelocity;
  time_until_tca_seconds: number;
  has_passed: boolean;
  refinement_status: string;
  achieved_tolerance_seconds: number | null;
  is_boundary_constrained: boolean;
  object_a: ConjunctionObjectState;
  object_b: ConjunctionObjectState;
  warnings: string[];
}

export interface ScreeningSummary {
  screening_id: string;
  dataset_id: string;
  screening_mode: ScreeningMode;
  start_time_utc: string;
  end_time_utc: string;
  generated_at_utc: string;
  evaluation_reference_time_utc: string;
  horizon_hours: number;
  coarse_step_seconds: number;
  threshold_km: number;
  target_norad_id: number | null;
  category_filter: string | null;
  result_limit: number;
  available_objects: number;
  selected_objects: number;
  filtered_out_objects: number;
  eligible_pairs: number;
  fully_screened_pairs: number;
  partially_screened_pairs: number;
  unprocessed_pairs: number;
  skipped_pairs: number;
  failed_objects: number;
  failed_propagation_samples: number;
  candidate_intervals: number;
  subdivided_intervals: number;
  unresolved_intervals: number;
  unexamined_intervals: number;
  refinement_failures: number;
  total_events_detected: number;
  retained_events: number;
  returned_events: number;
  is_truncated: boolean;
  is_count_incomplete: boolean;
  served_from_cache: boolean;
  computation_time_ms: number;
  coordinate_frame: string;
  propagation_model: string;
  data_source_status: DataSourceStatus;
  freshness: DataFreshness;
  offline_mode: boolean;
  reference_time_mode: ReferenceTimeMode;
  completeness: ScreeningCompleteness;
  warnings: string[];
}

export interface CollisionScreenResponse {
  summary: ScreeningSummary;
  events: ConjunctionEvent[];
}

export interface LatestCollisionSummaryResponse {
  has_completed_screening: boolean;
  is_based_on_older_dataset: boolean;
  message: string;
  summary: ScreeningSummary | null;
}

export type CollisionJobStatus =
  | 'queued'
  | 'running'
  | 'cancelling'
  | 'completed'
  | 'failed'
  | 'cancelled'
  | 'timed_out'
  | 'expired';

export interface CollisionJobProgress {
  stage: string;
  completed_units: number | null;
  total_units: number | null;
  percent: number | null;
  indeterminate: boolean;
  updated_at_utc: string;
}

export interface CollisionJobError {
  code: string;
  message: string;
  status_code: number;
}

export interface CollisionJobSubmitRequest {
  mode?: ScreeningMode;
  start_time?: string;
  horizon_hours?: number;
  coarse_step_seconds?: number;
  threshold_km?: number;
  target_norad_id?: number;
  category?: string;
  limit?: number;
  idempotency_key?: string;
  session_id?: string;
}

export interface CollisionCapabilitiesResponse {
  sync_max_horizon_hours: number;
  bg_max_horizon_hours: number;
  max_objects: number;
  max_pairs: number;
  max_coarse_pair_intervals: number;
  max_candidate_intervals: number;
  max_refinement_evals: number;
  max_limit: number;
  supported_steps_seconds: number[];
}

export interface CollisionJobStatusResponse {
  job_id: string;
  status: CollisionJobStatus;
  deduplicated: boolean;
  queue_position: number | null;
  progress: CollisionJobProgress;
  elapsed_execution_seconds: number | null;
  queue_wait_seconds: number;
  created_at_utc: string;
  started_at_utc: string | null;
  updated_at_utc: string;
  completed_at_utc: string | null;
  expires_at_utc: string | null;
  dataset_id: string | null;
  resolved_reference_time_utc: string | null;
  summary: ScreeningSummary | null;
  diagnostics: Record<string, unknown> | null;
  error: CollisionJobError | null;
}

export interface RiskComponentContributions {
  separation_score: number;
  urgency_score: number;
  relative_velocity_score: number;
  total_score: number;
  separation_weight: number;
  urgency_weight: number;
  relative_velocity_weight: number;
}

export interface DataConfidenceAssessment {
  confidence_level: DataConfidenceLevel;
  max_orbital_element_age_seconds: number | null;
  worst_freshness: DataFreshness;
  screening_completeness: ScreeningCompleteness | null;
  refinement_status: string;
  achieved_tolerance_seconds: number | null;
  is_boundary_constrained: boolean;
  missing_fields: string[];
  uncertainty_factors: string[];
  confidence_note: string;
}

export interface RecommendedAction {
  action_code: string;
  urgency_tier: string;
  requires_data_verification: boolean;
  requires_additional_validation: boolean;
  summary: string;
}

export interface ConjunctionRiskAssessment {
  event_id: string;
  dataset_id: string;
  object_a_norad_id: number;
  object_a_name: string;
  object_a_category: SatelliteCategory;
  object_b_norad_id: number;
  object_b_name: string;
  object_b_category: SatelliteCategory;
  tca_utc: string;
  assessment_reference_time_utc: string;
  time_until_tca_seconds: number;
  is_past_conjunction: boolean;
  minimum_separation_km: number;
  relative_speed_km_s: number;
  risk_score: number;
  risk_classification: RiskLevel;
  score_contributions: RiskComponentContributions;
  data_confidence: DataConfidenceAssessment;
  primary_factors: string[];
  recommended_priority: string;
  recommended_action: RecommendedAction;
  warnings: string[];
  scientific_limitations: string[];
  algorithm_version: string;
}

export interface BatchRiskAssessmentSummary {
  total_assessed: number;
  counts_by_risk_level: Record<string, number>;
  counts_by_confidence_level: Record<string, number>;
  upcoming_conjunctions_count: number;
  past_conjunctions_count: number;
  highest_upcoming_risk_event_id: string | null;
  highest_upcoming_risk_score: number | null;
  highest_risk_event_id: string | null;
  highest_risk_score: number | null;
  screening_completeness: ScreeningCompleteness | null;
  computation_time_ms: number;
  algorithm_version: string;
}

export interface BatchRiskAssessmentResponse {
  summary: BatchRiskAssessmentSummary;
  assessments: ConjunctionRiskAssessment[];
}

export interface ManeuverDeltaVInput {
  radial_m_s?: number;
  along_track_m_s?: number;
  cross_track_m_s?: number;
  gcrs_x_m_s?: number;
  gcrs_y_m_s?: number;
  gcrs_z_m_s?: number;
}

export interface ManeuverDeltaVSummary {
  input_frame: 'rtn' | 'gcrs';
  radial_m_s: number;
  along_track_m_s: number;
  cross_track_m_s: number;
  gcrs_x_m_s: number;
  gcrs_y_m_s: number;
  gcrs_z_m_s: number;
  gcrs_vx_km_s: number;
  gcrs_vy_km_s: number;
  gcrs_vz_km_s: number;
  magnitude_m_s: number;
  magnitude_km_s: number;
}

export interface ClosestApproachResult {
  tca_utc: string | null;
  tca_elapsed_seconds: number | null;
  minimum_separation_km: number | null;
  relative_speed_km_s: number | null;
  status: string;
  refinement_iterations: number;
  function_evaluations: number;
  warnings: string[];
}

export interface CandidateResult {
  candidate_id: string;
  burn_time_utc: string;
  delta_v: ManeuverDeltaVSummary;
  post_maneuver_closest_approach: ClosestApproachResult;
  nominal_reference_separation_km: number | null;
  separation_improvement_km: number | null;
  separation_improvement_fraction: number | null;
  integration_status: string;
  continuous_domain_status: string;
  suitability_status: string;
  candidate_status: string;
  is_pareto_optimal: boolean;
  not_yet_secondary_screened: boolean;
  function_evaluations: number;
  computation_time_seconds: number;
  warnings: string[];
}

export interface SecondaryEncounterComparison {
  association_id: string;
  secondary_norad_id: number;
  secondary_name: string;
  secondary_category: SatelliteCategory;
  is_original_conjunction_object: boolean;
  nominal_tca_utc: string | null;
  nominal_separation_km: number | null;
  maneuvered_tca_utc: string | null;
  maneuvered_separation_km: number | null;
  separation_change_km: number | null;
  association_status: string;
  crosses_reporting_threshold: boolean;
  violates_secondary_constraint: boolean;
  search_completeness: ScreeningCompleteness;
  warnings: string[];
}

export interface CatalogCoverageSummary {
  objects_considered: number;
  eligible_objects: number;
  excluded_objects: number;
  fully_assessed_objects: number;
  partially_assessed_objects: number;
  unexamined_objects: number;
  broad_phase_time_seconds: number;
  narrow_phase_time_seconds: number;
  reconstruction_time_seconds: number;
}

export interface SecondaryScreeningResult {
  screening_id: string;
  finalist_ref_id: string;
  candidate_id: string;
  target_norad_id: number;
  burn_time_utc: string;
  delta_v: ManeuverDeltaVSummary;
  final_status: string;
  capability_status: string;
  original_encounter_comparison: SecondaryEncounterComparison | null;
  secondary_encounters: SecondaryEncounterComparison[];
  total_secondary_encounters_detected: number;
  newly_introduced_count: number;
  worsened_existing_count: number;
  improved_existing_count: number;
  conflict_count: number;
  max_secondary_risk_score: number | null;
  max_secondary_risk_level: RiskLevel | null;
  coverage: CatalogCoverageSummary;
  completeness: ScreeningCompleteness;
  reason_codes: string[];
  expires_at_utc: string;
  warnings: string[];
  scientific_limitations: string[];
}

export interface ModelDisagreementReport {
  status: string;
  metrics?: {
    max_position_diff_km: number;
    tca_position_diff_km: number | null;
    max_velocity_diff_km_s: number;
  } | null;
  note: string;
  warnings: string[];
}

export interface FinalManeuverAssessmentRequest {
  conjunction_event_id: string;
  target_norad_id: number;
  secondary_norad_id: number;
  burn_window_start_utc: string;
  burn_window_end_utc: string;
  evaluation_horizon_hours: number;
  min_delta_v_m_s: number;
  max_delta_v_m_s: number;
  target_separation_km: number;
  secondary_threshold_km?: number;
  min_secondary_separation_km?: number;
  max_acceptable_risk_level?: RiskLevel;
  max_finalists_to_screen?: number;
  search_profile: 'default' | 'extended';
  max_candidates: number;
  max_wall_clock_seconds: number;
  dynamics_model: 'central_gravity' | 'central_plus_j2';
  evaluation_reference_time_utc?: string | null;
}

export interface FinalManeuverAssessmentResponse {
  result_id: string;
  assessment_id: string;
  conjunction_event_id: string;
  dataset_id: string;
  evaluation_reference_time_utc: string;
  original_catalog_encounter: ConjunctionEvent;
  original_risk_assessment: ConjunctionRiskAssessment;
  optimization_status: string;
  candidates_evaluated: number;
  candidates_suitable: number;
  selected_candidate: CandidateResult | null;
  selected_burn_time_utc: string | null;
  selected_delta_v: ManeuverDeltaVSummary | null;
  original_tca_utc: string;
  maneuvered_tca_utc: string | null;
  representation_consistent_improvement_km: number | null;
  secondary_screening: SecondaryScreeningResult | null;
  newly_introduced_encounters: SecondaryEncounterComparison[];
  worsened_existing_encounters: SecondaryEncounterComparison[];
  evaluated_finalist_outcomes: SecondaryScreeningResult[];
  assessment_completeness: string;
  catalog_coverage: CatalogCoverageSummary | null;
  screening_completeness: ScreeningCompleteness | null;
  candidate_suitability: string | null;
  final_status: string;
  capability_status: string;
  model_disagreement: ModelDisagreementReport | null;
  data_freshness: DataFreshness;
  data_source_status: DataSourceStatus;
  execution_time_seconds: number;
  reason_codes: string[];
  expires_at_utc: string;
  warnings: string[];
  scientific_limitations: string[];
}

export interface TrajectorySamples {
  timestamps_utc: string[];
  positions_gcrs_km: CartesianPosition[];
  velocities_gcrs_km_s: CartesianVelocity[];
}

export interface OrbitalStateVector {
  timestamp_utc: string;
  position_gcrs_km: CartesianPosition;
  velocity_gcrs_km_s: CartesianVelocity;
}

export interface DeviationMetrics {
  max_position_diff_km: number;
  final_position_diff_km: number;
  tca_position_diff_km: number | null;
  max_velocity_diff_km_s: number;
  final_velocity_diff_km_s: number;
  tca_velocity_diff_km_s: number | null;
}

export interface NumericalDiagnosticsReport {
  finite_state_valid: boolean;
  continuous_domain_status: string;
  diagnostics_passed: boolean;
  convergence_verified: boolean;
  baseline_max_rel_energy_drift: number | null;
  baseline_max_rel_angmom_drift: number | null;
  maneuvered_max_rel_energy_drift: number | null;
  maneuvered_max_rel_angmom_drift: number | null;
  zero_dv_equivalence_verified: boolean;
  derivative_consistency_error_km_s: number | null;
  small_maneuver_near_resolution: boolean;
  warnings: string[];
}

export interface ParetoFrontierEntry {
  candidate_id: string;
  delta_v_magnitude_m_s: number;
  post_maneuver_separation_km: number;
}

export interface PublicFinalistSummary {
  finalist_ref_id: string;
  candidate_id: string;
  burn_time_utc: string;
  delta_v: ManeuverDeltaVSummary;
  post_maneuver_separation_km: number | null;
  is_pareto_optimal: boolean;
  expires_at_utc: string;
}

export interface PublicManeuverOptimizeRequest {
  conjunction_event_id: string;
  target_norad_id: number;
  secondary_norad_id: number;
  burn_window_start_utc: string;
  burn_window_end_utc: string;
  evaluation_horizon_hours: number;
  min_delta_v_m_s: number;
  max_delta_v_m_s: number;
  target_separation_km: number;
  lead_time_seconds?: number;
  search_profile: 'default' | 'extended';
  max_candidates: number;
  max_wall_clock_seconds: number;
  dynamics_model: 'central_gravity' | 'central_plus_j2';
  evaluation_reference_time_utc?: string | null;
}

export interface PublicManeuverOptimizeResponse {
  result_id: string;
  optimization_id: string;
  status: string;
  candidates_evaluated: number;
  candidates_suitable: number;
  candidates_pareto_optimal: number;
  pareto_frontier: ParetoFrontierEntry[];
  selected_min_dv: CandidateResult | null;
  selected_max_separation: CandidateResult | null;
  selected_balanced: CandidateResult | null;
  selected_below_target: CandidateResult | null;
  all_candidates: CandidateResult[];
  finalist_references: PublicFinalistSummary[];
  total_computation_time_seconds: number;
  global_budget_exhausted: boolean;
  expires_at_utc: string;
  warnings: string[];
  scientific_limitations: string[];
}

export interface PublicManeuverSimulateRequest {
  conjunction_event_id: string;
  target_norad_id: number;
  maneuver_time_utc: string;
  horizon_hours: number;
  delta_v: ManeuverDeltaVInput;
  dynamics_model: 'central_gravity' | 'central_plus_j2';
  evaluation_reference_time_utc?: string | null;
  output_step_seconds?: number;
}

export interface ManeuverSimulationResult {
  simulation_id: string;
  context_id: string;
  dataset_id: string;
  target_norad_id: number;
  target_object_name: string;
  target_category: SatelliteCategory;
  conjunction_event_id: string | null;
  capability_status: string;
  maneuver_time_utc: string;
  evaluation_reference_time_utc: string;
  simulation_start_utc: string;
  simulation_end_utc: string;
  actual_completed_duration_seconds: number;
  validated_interval_end_seconds: number | null;
  initial_pre_maneuver_state: OrbitalStateVector;
  initial_post_maneuver_state: OrbitalStateVector;
  delta_v: ManeuverDeltaVSummary;
  baseline_numerical_trajectory: TrajectorySamples;
  maneuvered_numerical_trajectory: TrajectorySamples;
  sgp4_reference_trajectory: TrajectorySamples | null;
  maneuver_induced_deviations: DeviationMetrics | null;
  model_disagreement: ModelDisagreementReport;
  numerical_diagnostics: NumericalDiagnosticsReport;
  integration_status: string;
  suitability_status: string;
  orbital_epoch_utc: string | null;
  retrieved_at_utc: string;
  data_source_status: DataSourceStatus;
  freshness: DataFreshness;
  warnings: string[];
  scientific_limitations: string[];
}

export interface PublicResultEnvelope {
  result_id: string;
  result_type: 'optimization' | 'secondary_screening' | 'final_assessment' | string;
  expires_at_utc: string;
  estimated_bytes?: number;
  final_assessment_result?: FinalManeuverAssessmentResponse | null;
}

export interface SessionCreateResponse {
  session_id: string;
  context_version: number;
  created_at_utc: string;
  expires_at_utc: string;
  security_note: string;
}

export interface ConversationTurnRecord {
  turn_index: number;
  timestamp_utc: string;
  user_query: string;
  intent: string;
  outcome_status: string;
  assistant_summary: string;
  referenced_norad_ids: number[];
  conjunction_event_id: string | null;
  maneuver_result_id: string | null;
}

export interface SessionContextState {
  session_id: string;
  context_version: number;
  created_at_utc: string;
  updated_at_utc: string;
  expires_at_utc: string;
  selected_norad_ids: number[];
  primary_norad_id: number | null;
  secondary_norad_id: number | null;
  selected_conjunction_event_id: string | null;
  dataset_id: string | null;
  selected_maneuver_result_ids: string[];
  primary_maneuver_result_id: string | null;
  turns: ConversationTurnRecord[];
}

export interface TrustedFact {
  fact_id: string;
  category: string;
  label: string;
  value: string;
  unit: string | null;
  numeric_value: number | null;
  timestamp_utc: string | null;
  norad_id: number | null;
  source_service: string;
}

export interface GroundedModelPayload {
  summary: string;
  explanation: string;
  referenced_fact_ids: string[];
  referenced_evidence_ids: string[];
  supported_interpretation: string[];
  uncertainty_and_limitations: string[];
  missing_information: string[];
}

export interface CitationRecord {
  citation_id: string;
  chunk_id: string;
  doc_id: string;
  doc_title: string;
  doc_version: string;
  source_authority: string;
  document_type: string;
  official_url: string | null;
  page_start: number | null;
  page_end: number | null;
  heading_path: string[];
  supporting_text: string;
}

export interface DecisionSupportRequest {
  user_query: string;
  session_id?: string | null;
  expected_context_version?: number | null;
  explicit_norad_ids?: number[];
  explicit_conjunction_event_id?: string | null;
  explicit_dataset_id?: string | null;
  explicit_maneuver_result_ids?: string[];
  include_rag_evidence?: boolean;
  allow_llm_interpretation?: boolean;
  allow_historical_snapshot?: boolean;
  simulation_scenario_id?: string | null;
  simulation_session_id?: string | null;
  expected_simulation_version?: string | null;
  expected_avoidance_version?: string | null;
}

export interface DecisionSupportResponse {
  schema_version: string;
  request_id: string;
  session_id: string;
  context_version: number;
  generated_at_utc: string;
  resolved_intent: string;
  outcome_status: string;
  direct_answer: string;
  authoritative_facts: TrustedFact[];
  ai_interpretation: GroundedModelPayload | null;
  simulation_evidence?: SimulationEvidenceSnapshot | null;
  risk_summary: {
    risk_score: number | null;
    risk_classification: RiskLevel | null;
    data_confidence_level: DataConfidenceLevel | null;
    recommended_action_code: string | null;
    recommended_priority: string | null;
    is_heuristic_risk_score: boolean;
    pc_available: boolean;
    pc_unavailability_reason: string;
    is_upcoming_conjunction: boolean | null;
  } | null;
  modeled_constraint_outcome: {
    result_id: string;
    final_status: string;
    modeled_constraints_met: boolean;
    operationally_approved: boolean;
    reason_codes: string[];
  } | null;
  resolved_citations: CitationRecord[];
  suggested_next_steps: string[];
  missing_information: string[];
  uncertainty_and_limitations: string[];
  physics_completeness: string;
  evidence_sufficiency: string;
  validation_status: string;
  is_abstention: boolean;
  warnings: string[];
  error: { code?: string; message?: string } | null;
}

export interface KnowledgeStatusResponse {
  state: string;
  corpus_version: string | null;
  processing_id: string | null;
  index_id: string | null;
  embedding_model_provisioned: boolean;
  reranker_model_provisioned: boolean;
  models_loaded: boolean;
  eligible_chunks_count: number | null;
  warnings: string[];
}

export interface RetrievedEvidenceItem {
  evidence_id: string;
  rank: number;
  chunk_id: string;
  semantic_rank?: number | null;
  lexical_rank?: number | null;
  bm25_score?: number | null;
  rrf_score?: number | null;
  reranker_raw_score?: number | null;
  final_score: number;
  citation: CitationRecord;
}

export interface KnowledgeRetrievalResponse {
  evidence_contract_version: string;
  original_query: string;
  normalized_query: string;
  query_intent: string;
  actual_retrieval_mode: string;
  sufficiency_state: string;
  degraded: boolean;
  warnings: string[];
  evidence_items: RetrievedEvidenceItem[];
  omitted_relevant_count: number;
  corpus_version: string;
  processing_id: string;
  index_id: string;
  ranking_config_id: string;
  embedding_model_id: string;
  reranker_model_id: string | null;
  timings_ms: Record<string, number>;
  served_from_cache: boolean;
}

// ---------------------------------------------------------------------------
// Collision Simulation Laboratory (Step 7)
// ---------------------------------------------------------------------------

export type SimulationMode = 'predicted_close_approach' | 'hypothetical_collision';
export type SimulationSourceType = 'trusted_conjunction' | 'archived_demo';
export type SimulationFrame = 'gcrs' | 'encounter_local' | 'itrf';
export type SimulationObjectRole = 'primary' | 'secondary';
export type SimulationScenarioStatus = 'ready' | 'partial' | 'expired';

export interface PhysicalVsDisplayMetadata {
  physical_radii_km: Record<string, number>;
  display_scale_note: string;
  symbolic_model_ids: Record<string, string>;
  orientation_convention: string;
}

export interface EncounterLocalFrameBasis {
  frame_name: string;
  origin_description: string;
  origin_gcrs_km: [number, number, number];
  origin_velocity_gcrs_km_s: [number, number, number];
  x_axis_gcrs: [number, number, number];
  y_axis_gcrs: [number, number, number];
  z_axis_gcrs: [number, number, number];
  degenerate_fallback_used: boolean;
  velocity_note: string;
}

export interface HypotheticalCollisionAssumption {
  modified_object_role: SimulationObjectRole;
  modified_norad_cat_id: number;
  applied_displacement_km: [number, number, number];
  applied_displacement_magnitude_km: number;
  taper_function: string;
  original_miss_distance_km: number;
  hypothetical_miss_distance_km: number;
  hypothetical_impact_time_utc: string;
  limitations: string[];
}

export interface Step8PlaybackExtension {
  tca_utc: string;
  window_start_utc: string;
  window_end_utc: string;
  recommended_step_seconds: number;
  tca_offset_seconds: number;
}

export interface Step9ImpactExtension {
  impact_time_utc: string | null;
  impact_location_gcrs_km: [number, number, number] | null;
  pre_impact_primary_velocity_gcrs_km_s: [number, number, number] | null;
  pre_impact_secondary_velocity_gcrs_km_s: [number, number, number] | null;
  illustrative_mass_kg: Record<string, number>;
  deterministic_seed: number;
  fragmentation_model_id: string;
}

export interface Step10AvoidanceExtension {
  maneuverable_roles: SimulationObjectRole[];
  recommended_maneuver_role: SimulationObjectRole | null;
  avoidance_trajectory_slot_available: boolean;
}

export interface SimulationSourceMetadata {
  source_type: SimulationSourceType;
  source_label: string;
  event_id: string;
  dataset_id: string | null;
  job_id: string | null;
  evaluation_reference_time_utc: string;
  screening_completeness: string;
  orbital_element_ages_days: Record<string, number | null>;
  original_tca_utc: string;
  original_miss_distance_km: number;
  original_relative_velocity_km_s: number;
  original_risk_score: number | null;
  original_risk_classification: string | null;
  scientific_confidence: string | null;
}

export interface SimulationObjectMetadata {
  norad_cat_id: number;
  object_name: string;
  category: string;
  role: SimulationObjectRole;
  epoch: string | null;
  orbital_element_age_days: number | null;
  symbolic_model_id: string;
}

export interface SimulationScenarioMetadata {
  scenario_id: string;
  mode: SimulationMode;
  status: SimulationScenarioStatus;
  created_at_utc: string;
  expires_at_utc: string;
  window_before_seconds: number;
  window_after_seconds: number;
  step_seconds: number;
  sample_count: number;
  primary_object: SimulationObjectMetadata;
  secondary_object: SimulationObjectMetadata;
  source: SimulationSourceMetadata;
  encounter_local_frame: EncounterLocalFrameBasis;
  hypothetical_assumption: HypotheticalCollisionAssumption | null;
  physical_vs_display: PhysicalVsDisplayMetadata;
  step8_playback: Step8PlaybackExtension;
  step9_impact: Step9ImpactExtension;
  step10_avoidance: Step10AvoidanceExtension;
  warnings: string[];
  scientific_disclaimer: string;
}

export interface SimulationTrajectorySample {
  t_utc: string;
  t_rel_tca_seconds: number;
  is_tca: boolean;
  primary_gcrs_km: [number, number, number] | null;
  primary_vel_gcrs_km_s: [number, number, number] | null;
  secondary_gcrs_km: [number, number, number] | null;
  secondary_vel_gcrs_km_s: [number, number, number] | null;
  primary_local_km: [number, number, number] | null;
  secondary_local_km: [number, number, number] | null;
  primary_itrf_km: [number, number, number] | null;
  secondary_itrf_km: [number, number, number] | null;
  separation_km: number | null;
  relative_speed_gcrs_km_s: number | null;
  primary_orientation_quat: [number, number, number, number] | null;
  secondary_orientation_quat: [number, number, number, number] | null;
  valid: boolean;
  invalid_reason: string | null;
}

export interface SimulationTrajectoryResponse {
  scenario_id: string;
  mode: SimulationMode;
  frame: SimulationFrame;
  window_start_utc: string;
  window_end_utc: string;
  tca_utc: string;
  step_seconds: number;
  sample_count: number;
  valid_sample_count: number;
  invalid_sample_count: number;
  minimum_sampled_separation_km: number | null;
  minimum_sampled_separation_t_rel_s: number | null;
  samples: SimulationTrajectorySample[];
  warnings: string[];
}

export interface SimulationCapabilitiesResponse {
  max_half_window_seconds: number;
  min_step_seconds: number;
  max_step_seconds: number;
  default_window_before_seconds: number;
  default_window_after_seconds: number;
  default_step_seconds: number;
  max_samples_per_scenario: number;
  max_scenarios: number;
  scenario_ttl_seconds: number;
  archived_demo_available: boolean;
  archived_demo_label: string;
  supported_modes: SimulationMode[];
  supported_frames: SimulationFrame[];
}

export interface SimulationFromConjunctionRequest {
  event_id: string;
  dataset_id?: string | null;
  job_id?: string | null;
  mode: SimulationMode;
  window_before_seconds: number;
  window_after_seconds: number;
  step_seconds: number;
}

export interface SimulationArchivedDemoRequest {
  mode: SimulationMode;
  window_before_seconds: number;
  window_after_seconds: number;
  step_seconds: number;
}

export interface SimulationContextLink {
  eventId: string;
  datasetId: string | null;
  jobId: string | null;
  primaryNoradId: number;
  primaryName: string;
  secondaryNoradId: number;
  secondaryName: string;
  tcaUtc: string;
  minimumSeparationKm: number;
}

export type SecondaryScreeningStatus =
  | 'completed'
  | 'partial'
  | 'not_performed'
  | 'unavailable';

export interface SimulationAvoidanceRequest {
  target_role: SimulationObjectRole;
  lead_time_seconds: number;
  radial_m_s: number;
  along_track_m_s: number;
  cross_track_m_s: number;
}

export interface SimulationAvoidanceSample {
  t_utc: string;
  t_rel_tca_seconds: number;
  adjusted_gcrs_km: [number, number, number];
  adjusted_local_km: [number, number, number];
  adjusted_itrf_km: [number, number, number];
  adjusted_separation_km: number;
  original_separation_km: number;
  post_burn: boolean;
}

export interface SimulationAvoidanceResponse {
  scenario_id: string;
  target_role: SimulationObjectRole;
  target_norad_cat_id: number;
  target_object_name: string;
  maneuver_burn_utc: string;
  maneuver_burn_t_rel_s: number;
  delta_v_rtn_m_s: [number, number, number];
  delta_v_gcrs_m_s: [number, number, number];
  delta_v_magnitude_m_s: number;
  dynamics_model: string;
  original_miss_distance_km: number;
  adjusted_miss_distance_km: number;
  miss_distance_change_km: number;
  original_tca_utc: string;
  adjusted_tca_utc: string;
  adjusted_tca_t_rel_s: number;
  adjusted_minimum_at_window_boundary: boolean;
  secondary_screening_status: SecondaryScreeningStatus;
  secondary_screening_note: string;
  maneuver_authority_note: string;
  limitations: string[];
  samples: SimulationAvoidanceSample[];
}

export type ManeuverOutcomeClassification =
  | 'improved'
  | 'worsened'
  | 'no_meaningful_change';

export interface SimulationManeuverComparison {
  original_miss_distance_km: number;
  adjusted_miss_distance_km: number;
  signed_separation_change_km: number;
  separation_ratio: number | null;
  percentage_change: number | null;
  tca_shift_seconds: number;
  total_delta_v_m_s: number;
  outcome_classification: ManeuverOutcomeClassification;
  meaningful_change_threshold_km: number;
  secondary_screening_status: SecondaryScreeningStatus;
  note: string;
}

export interface SimulationEvidenceSnapshot {
  scenario_id: string;
  scenario_version: string;
  avoidance_version: string;
  retrieved_at_utc: string;
  mode: SimulationMode;
  status: SimulationScenarioStatus;
  source_type: SimulationSourceType;
  source_label: string;
  event_id: string;
  dataset_id: string | null;
  job_id: string | null;
  created_at_utc: string;
  expires_at_utc: string;
  evaluation_reference_time_utc: string;
  screening_completeness: string;
  primary_object: SimulationObjectMetadata;
  secondary_object: SimulationObjectMetadata;
  original_tca_utc: string;
  original_miss_distance_km: number;
  original_relative_velocity_km_s: number;
  original_risk_score: number | null;
  original_risk_classification: string | null;
  scientific_confidence: string | null;
  reference_frames: string[];
  hypothetical_assumption: HypotheticalCollisionAssumption | null;
  representative_fragment_seed: number | null;
  avoidance_available: boolean;
  avoidance_target_object: string | null;
  avoidance_burn_utc: string | null;
  avoidance_lead_time_seconds: number | null;
  avoidance_delta_v_rtn_m_s: [number, number, number] | null;
  avoidance_dynamics_model: string | null;
  maneuver_comparison: SimulationManeuverComparison | null;
  scientific_limitations: string[];
}

export interface SimulationReportCitation {
  title: string;
  section_or_page: string | null;
  source_url: string | null;
  chunk_id: string;
}

export interface SimulationReportResponse {
  report_id: string;
  title: string;
  generated_at_utc: string;
  evidence_snapshot: SimulationEvidenceSnapshot;
  executive_summary: string;
  ai_interpretation: string | null;
  ai_interpretation_status: string;
  ai_evidence_version: string | null;
  citations: SimulationReportCitation[];
  disclosures_and_limitations: string[];
}

export interface SimulationAiLinkContext {
  scenarioId: string;
  scenarioVersion: string;
  avoidanceVersion: string;
  avoidanceStale: boolean;
}


// ---------------------------------------------------------------------------
// Kessler Sentinel (24/7 Early-Warning & Watchlist Monitoring)
// ---------------------------------------------------------------------------

export type SentinelFrequencyPreset = '1m' | '5m' | '15m' | '30m' | 'custom';
export type SentinelWorkerState = 'stopped' | 'starting' | 'monitoring' | 'scanning' | 'degraded' | 'failed';

export interface CatalogRefreshStatusResponse {
  catalog_version: string;
  data_source: string;
  refresh_status: string;
  data_freshness: string;
  degraded: boolean;
  last_refresh_attempt_at: string | null;
  last_successful_refresh_at: string | null;
  next_eligible_refresh_at: string | null;
  latest_orbital_epoch: string | null;
  last_successful_scan_at: string | null;
  consecutive_failures: number;
  last_error: string | null;
  last_changed_count: number;
  record_count: number;
  refresh_interval_seconds: number;
}

export interface WatchlistItemResponse {
  norad_cat_id: number;
  object_name: string;
  category: string;
  added_at: string;
  in_catalog: boolean;
  orbital_epoch: string | null;
  data_freshness: string;
  monitoring_status: string;
  status_detail: string | null;
}

export interface WatchlistResponse {
  items: WatchlistItemResponse[];
  count: number;
  max_satellites: number;
}

export interface SentinelEncounterSummary {
  event_id: string;
  dataset_id: string;
  primary_norad_id: number;
  primary_name: string;
  secondary_norad_id: number;
  secondary_name: string;
  tca_utc: string;
  time_remaining_seconds: number;
  miss_distance_km: number;
  relative_velocity_km_s: number;
  risk_level: string;
  risk_score: number;
  is_archived_demo: boolean;
}

export interface SentinelStatusResponse {
  sentinel_enabled: boolean;
  worker_state: SentinelWorkerState;
  worker_health: string;
  monitoring_enabled: boolean;
  frequency_preset: SentinelFrequencyPreset;
  scan_interval_seconds: number;
  effective_interval_seconds: number | null;
  measured_interval_seconds?: number | null;
  last_scan_complete?: boolean;
  interval_performance_warning: string | null;
  horizon_hours: number;
  last_scan_at: string | null;
  last_successful_scan_at: string | null;
  next_scheduled_scan_at: string | null;
  last_scan_duration_seconds: number | null;
  monitored_satellite_count: number;
  base_catalog_count?: number;
  imported_count?: number;
  import_capacity?: number;
  import_slots_used?: number;
  screened_object_count: number;
  active_catalog_version: string;
  screening_coverage_note: string;
  encounters: SentinelEncounterSummary[];
  last_error: string | null;
  catalog_refresh: CatalogRefreshStatusResponse;
}

export interface TelegramStatusResponse {
  configured: boolean;
  enabled: boolean;
  verified: boolean;
  chat_id: string;
  alert_risk_levels: string[];
  last_delivery_status: string | null;
  last_delivery_at: string | null;
  last_error: string | null;
  total_alerts_sent: number;
}

export interface TelegramAlertRecord {
  alert_id: string;
  encounter_key: string;
  primary_norad_id: number;
  primary_name: string;
  secondary_norad_id: number;
  secondary_name: string;
  tca_utc: string;
  miss_distance_km: number;
  relative_velocity_km_s: number;
  risk_level: string;
  risk_score: number;
  status: string;
  attempts: number;
  is_test: boolean;
  acknowledged: boolean;
  acknowledged_at: string | null;
  last_error: string | null;
  created_at: string;
  sent_at: string | null;
}

export interface SentinelManualManeuverRequest {
  event_id: string;
  dataset_id: string;
  target_norad_id: number;
  lead_time_seconds: number;
  delta_v_magnitude_m_s?: number | null;
  direction?: string;
  radial_m_s?: number;
  along_track_m_s?: number;
  cross_track_m_s?: number;
  run_secondary_screening?: boolean;
}

export interface SentinelManualManeuverResponse {
  event_id: string;
  dataset_id: string;
  target_norad_id: number;
  original_miss_distance_km: number;
  modified_miss_distance_km: number;
  miss_distance_delta_km: number;
  original_tca_utc: string;
  modified_tca_utc: string;
  tca_shift_seconds: number;
  delta_v_magnitude_m_s: number;
  delta_v_rtn_m_s: [number, number, number];
  lead_time_seconds: number;
  secondary_screening_performed: boolean;
  secondary_conjunctions_count: number | null;
  secondary_screening_status: string;
  recommendation_note: string;
  scientific_disclaimer: string;
}

export interface InternalDashboardAlert {
  freshness: string;
  alert_id: string;
  encounter_key: string;
  event_id: string;
  dataset_id: string;
  primary_norad_id: number;
  primary_name: string;
  secondary_norad_id: number;
  secondary_name: string;
  tca_utc: string;
  miss_distance_km: number;
  relative_velocity_km_s: number;
  risk_level: string;
  risk_score: number;
  is_archived_demo: boolean;
  acknowledged: boolean;
  acknowledged_at: string | null;
  created_at: string;
}
