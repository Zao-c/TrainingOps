import { request } from './client';

export type Lesson = { lesson_id: string; title: string; sequence_no: number; scheduled_at: string };
export type Course = { project_id: string; title: string; course_code: string; lessons: Lesson[] };
export type Review = { verdict: string; comment: string };
export type SubmissionReview = Review & { reviewer_hash?: string; created_at?: string };
export type Submission = { claim_id: string; version: string; version_no?: number; title: string; student: string;
  student_hash?: string; class_id?: string; submitted_at: string; review: SubmissionReview | null };
export type DeckPage = { title: string; lead: string; points: string[] };
export type DeckMaterial = { title: string; body: string };
export type Deck = { revision: number; published_revision: number; has_draft: boolean; source: string;
  pages: DeckPage[]; materials: DeckMaterial[] };
export type Task = { task_id: string; title: string; goal: string; status: string; task_version_id: string };
export type Equipment = { id: string; name: string; status: string };
export type ResourceNode = { node_id: string; name: string; kind: string; parent_id: string | null };
export type Ticket = { id: string; equipment: string; status: string; description: string };
export type Plan = { id: string; title: string; status: string; revision: number };

/** TO-06 / PRD-02：待审队列的状态过滤，与后端 src/tasks/review.py 的白名单逐字一致。
 *  后端对未知值返回 400 FAIL_SCHEMA 而不是静默退化成 all，所以这里必须是联合类型，
 *  让拼错的状态在编译期就被挡住。 */
export type BacklogStatus = 'pending' | 'reviewed' | 'all';

/** 后端 submission_backlog() 的分页回执：所有数字都是库里的 COUNT(*)，与页大小无关。 */
export type SubmissionPage = {
  pending_total: number; reviewed_total: number; total: number;
  returned: number; limit: number; offset: number; has_more: boolean; status: BacklogStatus;
};

/** 待审队列的查询参数：status 缺省时后端按 all 处理，limit 缺省 50（上限 200）。 */
export type SubmissionQuery = { status?: BacklogStatus; limit?: number; offset?: number };

export type SubmissionStepRecord = { event: string; note: string; created_at: string };
export type SubmissionStep = { step_no: number; title: string; detail: string; submitted: boolean;
  records: SubmissionStepRecord[] };

/** GET /api/teacher/submissions/{claim_id} 的只读详情（TO-05 / PRD-01）。
 *  steps 以**任务版本定义**为主轴，records 是学生在该步骤留下的实训原文；
 *  missing_steps 是未填写的步骤号。学生身份只有脱敏 hash + 展示名。 */
export type SubmissionDetail = {
  claim_id: string; task_version_id: string; version_no: number; task_id: string;
  title: string; goal: string; requirements: string;
  class_id: string; class_key: string;
  student: { user_hash: string; name: string };
  status: string; claimed_at: string; submitted_at: string;
  review: SubmissionReview | null;
  steps: SubmissionStep[]; missing_steps: number[]; step_event_count: number; complete: boolean;
};

export type Assets = SubmissionPage & { pending_bookings: number; submissions: Submission[];
  equipment: Equipment[]; tickets: Ticket[];
  usage: { id: string; booking: string; resource: string; status: string; started_at: string }[] };
export type Hold = { resource_id: string; date: string; start: string; end: string; why?: string };
type Proposal = { summary: string; holds: Hold[]; evidence_refs: string[] };
const api = '/api/teacher';
const path = (part: string) => encodeURIComponent(part);
const params = (cid: string) => '?class_id=' + path(cid);
/** 只拼接调用方显式给出的分页参数：不传就让后端用它的默认值（all / 50），
 *  避免前端自己写一份默认值与后端漂移。 */
const backlog = (page?: SubmissionQuery) => {
  if (!page) return '';
  const parts: string[] = [];
  if (page.status) parts.push('status=' + path(page.status));
  if (page.limit !== undefined) parts.push('limit=' + String(page.limit));
  if (page.offset !== undefined) parts.push('offset=' + String(page.offset));
  return parts.length ? '&' + parts.join('&') : '';
};
const lessonPath = (id: string) => api + '/lessons/' + path(id);
const planPath = (id: string) => api + '/plans/' + path(id);
export const teacher = {
  classes: () => request<{ classes: string[] }>(api + '/classes'),
  roster: (cid: string) => request<{ students: { student_id: string; name: string; status: string }[] }>(
    api + '/classes/' + path(cid) + '/students'),
  enroll: (cid: string, username: string) => request<{ student_id: string; created: boolean }>(
    api + '/classes/' + path(cid) + '/enrollments', { username }),
  courses: (cid: string) => request<{ courses: Course[]; plans: Plan[] }>(api + '/courses' + params(cid)),
  resources: (cid: string) => request<{ nodes: ResourceNode[] }>(api + '/resources' + params(cid)),
  workbench: (cid: string, page?: SubmissionQuery) => request<Assets>(api + '/workbench' + params(cid) + backlog(page)),
  /** 一次提交的只读详情：锁定版本 + 各步骤实训原文 + 缺项（TO-05 / PRD-01）。 */
  submission: (claimId: string) => request<SubmissionDetail>(api + '/submissions/' + path(claimId)),
  createLesson: (data: object) => request<{ lesson_id: string }>(api + '/lessons', data),
  deck: (id: string) => request<Deck>(lessonPath(id) + '/courseware'),
  saveDeck: (id: string, data: object) => request<{ revision: number }>(lessonPath(id) + '/courseware', data),
  publishDeck: (id: string, revision: number) => request<{ revision: number }>(lessonPath(id) + '/courseware/publish', { revision }),
  tasks: (cid: string) => request<{ tasks: Task[] }>(api + '/tasks' + params(cid)),
  createTask: (input: object) => request<Task>(api + '/tasks', input),
  publishTask: (lesson: string, task: string, operation_id: string) =>
    request<{ task_version_id: string }>(lessonPath(lesson) + '/publish', { task_id: task, operation_id }),
  review: (claim_id: string, verdict: string, comment: string, operation_id: string) =>
    request<{ items: { result: string; message?: string }[] }>(api + '/reviews/batch', { operation_id, items: [{ claim_id, verdict, comment }] }),
  studentReview: (id: string) => request<{ review: Review | null }>('/api/student/tasks/' + path(id) + '/review'),
  close: (ticket_id: string) => request('/api/booking/close', { ticket_id }),
  repair: (equipment_id: string, description: string) => request('/api/booking/repair', { equipment_id, description }),
  documents: (code: string) => request<{ documents: { doc_id: string; rel_path: string; course_name: string; page_count: number; slide_count: number }[] }>(
    '/api/library/documents?limit=80&course=' + path(code)),
  searchLibrary: (code: string, q: string) => request<{ assets: { asset_id: string; rel_path: string; unit_index: number }[] }>(
    '/api/library/search?limit=20&course=' + path(code) + '&q=' + path(q)),
  propose: (data: object) => request<{ proposal: Proposal | null; message?: string }>(api + '/goal/propose', data),
  createPlan: (lesson_id: string, title: string) => request<{ plan_id: string }>(api + '/plans', { lesson_id, title }),
  revision: (id: string, data: object) => request<{ revision_no: number }>(planPath(id) + '/revisions', data),
  planRevisions: (id: string) => request<{ revisions: { revision_no: number; summary: string;
    resource_holds: Hold[]; evidence_refs: string[] }[] }>(planPath(id) + '/revisions'),
  approvePlan: (plan_id: string, revision_no: number, operation_id: string) =>
    request<{ committed: boolean; outcome: string; receipt?: { status: string } }>(api + '/goal/approve', { plan_id, revision_no, operation_id }),
};
