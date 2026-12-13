import { useEffect } from 'react';
import { Button, Empty, Progress, Result, Spin, Tag } from 'antd';
import { ArrowRightOutlined, ReadOutlined } from '@ant-design/icons';
import { Link } from 'react-router-dom';
import { ApiError, type Course, type Lesson } from '../../api/client';

export const coursePath = (id: string) => '/learn/courses/' + encodeURIComponent(id);
export const classroomPath = (projectId: string, lessonId: string) =>
  coursePath(projectId) + '/lessons/' + encodeURIComponent(lessonId);
export const lessonPath = (id: string, lessonId: string) =>
  coursePath(id) + '?lesson=' + encodeURIComponent(lessonId);

export function Loading() {
  return <div className="route-status" aria-label="正在加载"><Spin size="large" /></div>;
}

export function ReadError({ error, retry, recheckSession }: {
  error: unknown; retry: () => void; recheckSession: () => Promise<void>;
}) {
  const status = error instanceof ApiError ? error.status : 0;
  useEffect(() => {
    if (status === 401 || status === 403) void recheckSession();
  }, [status, recheckSession]);
  const back = <Link to="/learn/courses">返回我的课程</Link>;
  if (status === 403) return <Result status="403" title="你没有权限查看此课程" extra={back} />;
  if (status === 404) return <Result status="404" title="找不到此课程" extra={back} />;
  if (status === 400) return <Result status="warning" title="课程链接无效" extra={back} />;
  return <Result status="error" title="暂时无法加载学习数据"
    extra={<Button type="primary" onClick={retry}>重试</Button>} />;
}

export function CourseCards({ courses }: { courses: Course[] }) {
  if (!courses.length) return <div className="surface empty-card"><Empty description="当前没有可学习的课程" /></div>;
  return <div className="course-grid">
    {courses.map(course => <article className="course-card" key={course.project_id}>
      <Link to={coursePath(course.project_id)} className="course-link">
        <div className={'course-cover ' + course.course_code.split('-')[0].toLowerCase()}>
          <span>{course.course_code || '校内课程'}</span>
        </div>
        <div className="course-body">
          <h3>{course.title}</h3>
          <p><ReadOutlined /> {course.progress.total} 个已发布课次</p>
          <CourseProgress course={course} />
          <span className="course-open">进入课程 <ArrowRightOutlined /></span>
        </div>
      </Link>
    </article>)}
  </div>;
}

export function CourseProgress({ course }: { course: Course }) {
  const { total, submitted } = course.progress;
  return <div className="course-progress">
    <span>已提交 {submitted} / {total}</span>
    {total > 0 && <Progress percent={Math.round(submitted / total * 100)}
      showInfo={false} strokeColor="var(--primary)" aria-label={'已提交 ' + submitted + ' 个课次'} />}
  </div>;
}

export function LessonStatus({ task }: { task: Lesson['task'] }) {
  if (task.state === 'submitted') return <Tag color="green">已提交</Tag>;
  if (task.state === 'claimed') return <Tag className="status-tag status-confirmed">进行中</Tag>;
  return <Tag>待学习</Tag>;
}
