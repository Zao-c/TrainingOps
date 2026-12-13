import { useCallback, useState } from 'react';
import { Alert, Button, Empty } from 'antd';
import { api } from '../../api/client';
import { useResource } from '../../app/useResource';
import { Loading, ReadError } from '../learning/components';
import { ChapterChat } from './ChapterChat';

export default function AssistantPage({ recheckSession }: { recheckSession: () => Promise<void> }) {
  const { result, retry } = useResource('assistant-courses', api.courses);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadError error={result.error} retry={retry} recheckSession={recheckSession} />;
  const courses = result.data.courses;
  return <section className="assistant-page">
    <header className="page-title"><h1>课程 AI 助教</h1><p>选择课程和章节，提问并查看课件出处。</p></header>
    {courses.length ? <CourseSelector courses={courses} /> : <Empty description="当前没有可提问的课程" />}
  </section>;
}

function CourseSelector({ courses }: { courses: { project_id: string; title: string }[] }) {
  const [projectId, setProjectId] = useState(courses[0].project_id);
  const [lessonId, setLessonId] = useState('');
  const load = useCallback(() => api.course(projectId), [projectId]);
  const { result, retry } = useResource(projectId, load);
  const lessons = result && 'data' in result ? result.data.course.lessons : [];
  const active = lessons.find(lesson => lesson.lesson_id === lessonId) || lessons[0];

  return <div className="surface assistant-workspace">
    <div className="assistant-selectors">
      <label>课程 <select aria-label="选择课程" value={projectId}
        onChange={event => { setProjectId(event.target.value); setLessonId(''); }}>
        {courses.map(course => <option key={course.project_id} value={course.project_id}>{course.title}</option>)}
      </select></label>
      <label>章节 <select aria-label="选择章节" value={active?.lesson_id ?? ''} disabled={!lessons.length}
        onChange={event => setLessonId(event.target.value)}>
        {lessons.map(lesson => <option key={lesson.lesson_id} value={lesson.lesson_id}>{lesson.title}</option>)}
      </select></label>
    </div>
    {!result ? <Loading /> : 'error' in result
      ? <Alert type="error" message="无法加载课程章节" action={<Button onClick={retry}>重试</Button>} />
      : active ? <ChapterChat key={active.lesson_id} projectId={projectId} lessonId={active.lesson_id} lessonTitle={active.title} />
        : <Empty description="这门课程还没有已发布章节" />}
  </div>;
}
