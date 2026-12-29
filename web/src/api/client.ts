export interface Progress {
  total: number;
  submitted: number;
  claimed: number;
}

export interface Course {
  project_id: string;
  title: string;
  course_code: string;
  class_id: string;
  progress: Progress;
}

export interface Lesson {
  lesson_id: string;
  title: string;
  sequence_no: number;
  has_courseware: boolean;
  scheduled_at: string | null;
  task: {
    version_id: string;
    revision: number;
    title: string;
    goal: string;
    steps: Array<{ step_no?: number; title: string; detail?: string }>;
    state: 'submitted' | 'claimed' | 'not_started';
  };
}

export type DetailedCourse = Course & { lessons: Lesson[] };

export interface HomeData {
  class_ids: string[];
  courses: Course[];
  resume: { project_id: string; course_title: string; lesson_id: string; lesson_title: string; kind?: 'courseware'; page?: number } | null;
  progress: Progress;
}

export interface Reading {
  page: number;
  visited: number[];
  revision: number;
  completed: boolean;
  notes: Record<string, string>;
}

export interface ClassroomData {
  project: { project_id: string; title: string };
  lesson: Lesson;
  pages: Array<{ title: string; lead: string; points: string[] }>;
  materials: Array<{ title: string; body: string }>;
  source: string | null;
  reading: Reading;
}

export interface Citation {
  chunk_id: string;
  title: string;
  locator: string;
  reason: string;
  context_text: string;
  kind: 'slide' | 'material';
  position: number;
}

export interface ChapterContext {
  lesson_id: string;
  lesson_title: string;
  task_version_id: string;
  current_step_index: number | null;
  current_step_title: string | null;
  workstation: string | null;
  equipment_name: string | null;
}

export interface EscalationInput {
  ai_hint: string;
  tried_methods: string;
  student_note: string;
}

export type EscalationContext = ChapterContext & EscalationInput & {
  current_step: { index: number; title: string } | null;
};

export interface AssistantTurn {
  answer?: string;
  hint?: { text: string } | null;
  chapter_context?: ChapterContext | null;
  model_status?: 'LOCAL_SUBSTITUTE' | 'REAL_MODEL' | 'DEGRADED';
  answer_mode?: string | null;
  router_degraded?: boolean;
  router_is_local_substitute?: boolean;
  error_code?: string | null;
  // A boolean indicates a committed write; false means an idempotent result.
  created?: boolean | null;
  readback_found?: boolean | null;
  operation_id?: string | null;
  safety_level?: string | null;
  safety_advisory?: string;
  safety_tier?: 'A' | 'B' | 'C' | null;
  interrupt_value?: { summary?: string; preview?: string; escalation_context?: EscalationContext } | null;
  rag_citations?: Pick<Citation, 'chunk_id' | 'title' | 'locator'>[];
}

export interface Identity {
  role: string;
  user_hash?: string;
  tenant_id?: string;
  class_scope_ids?: string[];
}

export class ApiError extends Error {
  constructor(public readonly status: number, public readonly detail?: string, public readonly reason?: string) {
    super('HTTP ' + status);
  }
}

export async function request<T>(path: string, data?: object, method = data ? 'POST' : 'GET', signal?: AbortSignal): Promise<T> {
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (data) {
    headers['Content-Type'] = 'application/json';
    const csrf = document.cookie.split('; ').find(value => value.startsWith('v2_csrf='));
    if (csrf) headers['X-CSRF-Token'] = csrf.slice('v2_csrf='.length);
  }
  const response = await fetch(path, {
    credentials: 'same-origin', headers, signal,
    method,
    body: data ? JSON.stringify(data) : undefined,
  });
  if (!response.ok) {
    const failure = await response.json().catch(() => null);
    throw new ApiError(response.status, failure?.message, failure?.detail?.reason_code);
  }
  return response.json() as Promise<T>;
}

export const api = {
  me: () => request<{ identity: Identity }>('/api/auth/me'),
  login: (data: { username: string; password: string }) => request('/api/auth/login', data),
  logout: () => request('/api/auth/logout', {}),
  home: () => request<HomeData>('/api/student/learning/home'),
  courses: () => request<{ courses: Course[] }>('/api/student/courses'),
  assistantTurn: (input: { thread_id: string; lesson_id: string; mode: string; message?: string;
    confirm_action?: 'CONFIRM' | 'CANCEL'; expected_operation_id?: string; escalation_context?: EscalationInput }) =>
    request<AssistantTurn>('/api/agent/turn', input),
  citation: (lessonId: string, citationId: string) => request<{ citation: Citation }>(
    '/api/student/lessons/' + encodeURIComponent(lessonId) + '/learning/citations/' + encodeURIComponent(citationId)),
  classroom: (id: string) => request<ClassroomData>('/api/student/lessons/' + encodeURIComponent(id) + '/learning'),
  saveReading: (id: string, change: { page: number; revision: number; note?: string }) =>
    request<{ reading: Reading }>('/api/student/lessons/' + encodeURIComponent(id) + '/learning/reading', change, 'PUT'),
  course: (id: string) => request<{ course: DetailedCourse }>('/api/student/courses/' + encodeURIComponent(id)),
};
