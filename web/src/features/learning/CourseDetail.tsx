import { useCallback } from 'react';
import { Empty } from 'antd';
import { ArrowLeftOutlined, CalendarOutlined, ReadOutlined } from '@ant-design/icons';
import { Link, useParams, useSearchParams } from 'react-router-dom';
import { api } from '../../api/client';
import { useResource } from '../../app/useResource';
import { classroomPath, CourseProgress, LessonStatus, lessonPath, Loading, ReadError } from './components';

export function CourseDetail({ recheckSession }: { recheckSession: () => Promise<void> }) {
  const { projectId = '' } = useParams();
  const [params] = useSearchParams();
  const loadCourse = useCallback(() => api.course(projectId), [projectId]);
  const { result, retry } = useResource(projectId, loadCourse);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadError error={result.error} retry={retry} recheckSession={recheckSession} />;

  const { course } = result.data;
  const selectedId = params.get('lesson');
  const current = selectedId ? course.lessons.find(lesson => lesson.lesson_id === selectedId)
    : course.lessons.find(lesson => lesson.task.state === 'claimed') ??
      course.lessons.find(lesson => lesson.task.state !== 'submitted') ?? course.lessons[0];
  return <>
    <Link className="return-link" to="/learn/courses"><ArrowLeftOutlined /> 我的课程</Link>
    <header className="surface course-heading">
      <div><p>{course.course_code} · {course.class_id}</p><h1>{course.title}</h1></div>
      <CourseProgress course={course} />
    </header>
    {course.lessons.length > 0 ? <div className="lesson-grid">
      <nav className="surface lesson-list" aria-label="课次目录">
        <h2><ReadOutlined /> 课次目录</h2>
        {course.lessons.map(lesson =>
          <Link key={lesson.lesson_id} to={lessonPath(projectId, lesson.lesson_id)}
            aria-current={lesson.lesson_id === current?.lesson_id ? 'true' : undefined}>
            <span className="lesson-no">{String(lesson.sequence_no).padStart(2, '0')}</span>
            <span>{lesson.title}</span><LessonStatus task={lesson.task} />
          </Link>)}
      </nav>
      <section className="surface lesson-detail">
        {current ? <>
          <div className="lesson-title"><div><p>第 {current.sequence_no} 课次</p><h2>{current.title}</h2></div>
            <LessonStatus task={current.task} /></div>
          {current.scheduled_at && <p className="muted"><CalendarOutlined /> {current.scheduled_at.replace('T', ' ')}</p>}
          <Link className="hero-action classroom-entry" to={classroomPath(projectId, current.lesson_id)}>
            <ReadOutlined /> {current.has_courseware ? '进入课件课堂' : '查看课件状态'}
          </Link>
          <h3>实训任务</h3><p><Link to={'/learn/tasks/' + current.task.version_id}>{current.task.title}</Link></p>
          <h3>学习目标</h3><p>{current.task.goal}</p>
          {current.task.steps.length > 0 && <><h3>实训步骤</h3>
            <ol>{current.task.steps.map((step, index) => <li key={index}>
              <strong>{step.title}</strong>{step.detail && <p>{step.detail}</p>}
            </li>)}</ol></>}
          <p className="muted">任务版本 {current.task.revision}</p>
        </> : <Empty description="找不到此课次，请从目录重新选择。" />}
      </section>
    </div> : <div className="surface empty-card"><Empty description="课程暂未发布课次" /></div>}
  </>;
}
