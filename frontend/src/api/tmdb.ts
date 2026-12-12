import { http } from '@/api/http'
import type { TMDBConfig } from '@/types/tmdb'

export async function fetchTMDBConfig() {
  const response = await http.get<TMDBConfig>('/tmdb/config')
  return response.data
}

export interface TMDBConnectivityTestResult {
  ok: boolean
  latency_ms: number
  message: string
  source: 'draft' | 'saved' | string
}

export async function testTMDBConnectivity(payload?: { api_key?: string | null }) {
  const response = await http.post<TMDBConnectivityTestResult>('/tmdb/test', payload || {}, {
    headers: { 'X-Silent-Toast': '1' },
  })
  return response.data
}

export async function patchTMDBConfig(payload: {
  api_key?: string | null
  language?: string | null
  poster_language?: string | null
  disable_guessit_tmdb_fallback_rename?: boolean | null
  guessit_tmdb_tv_rename_template?: string | null
  guessit_tmdb_movie_rename_template?: string | null
}) {
  const response = await http.patch<TMDBConfig>('/tmdb/config', payload)
  return response.data
}
