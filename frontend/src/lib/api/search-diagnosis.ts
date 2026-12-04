/**
 * Search diagnosis API client (#3101).
 *
 * `GET /api/v1/contexts/{id}/search-config/diagnosis` counts what a context
 * holds, to help choose its search settings. Session only, context editor or
 * above. Counts only: shares are computed by the caller.
 */

import { apiClient } from "./base";

export interface SearchDiagnosisOrigins {
  remembered: number;
  resource: number;
  turn: number;
}

export interface SearchDiagnosisTypeCount {
  type: string;
  count: number;
}

export interface SearchDiagnosisSample {
  /** The rows actually sampled (at most `limit`). */
  rows: number;
  limit: number;
  content_chars: number;
  cjk: number;
  code_like: number;
}

export interface SearchDiagnosis {
  context_id: string;
  memories: number;
  origins: SearchDiagnosisOrigins;
  types: SearchDiagnosisTypeCount[];
  other_types: { types: number; count: number };
  not_embedded: number;
  text_sample: SearchDiagnosisSample;
}

export async function getSearchDiagnosis(contextId: string): Promise<SearchDiagnosis> {
  return apiClient.get<SearchDiagnosis>(
    `/api/v1/contexts/${encodeURIComponent(contextId)}/search-config/diagnosis`,
  );
}
