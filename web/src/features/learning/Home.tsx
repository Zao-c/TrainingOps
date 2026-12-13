import { ArrowRightOutlined, CalendarOutlined, ReadOutlined, RightOutlined, ThunderboltOutlined } from '@ant-design/icons';
import { Link } from 'react-router-dom';
import { api } from '../../api/client';
import { useResource } from '../../app/useResource';
import { classroomPath, CourseCards, lessonPath, Loading, ReadError } from './components';

export function Home({ recheckSession }: { recheckSession: () => Promise<void> }) {
  const { result, retry } = useResource('home', api.home);
  if (!result) return <Loading />;
  if ('error' in result) return <ReadError error={result.error} retry={retry} recheckSession={recheckSession} />;
  const { courses, class_ids, progress, resume } = result.data;
  const continueTo = resume?.kind === 'courseware'
    ? classroomPath(resume.project_id, resume.lesson_id)
    : resume ? lessonPath(resume.project_id, resume.lesson_id) : '/learn/courses';
  return <>
    <section className="hero" aria-labelledby="home-title">
      <div className="hero-copy">
        <p className="hero-kicker"><span /> 工业技术与智能制造</p>
        <h1 id="home-title">我的学习</h1>
        <p>查看课程、继续实训，并安排设备使用。</p>
        <Link className="hero-action" to={continueTo}>
          {resume ? '继续学习' : '查看我的课程'} <ArrowRightOutlined />
        </Link>
      </div>
      {class_ids.length > 0 && <div className="hero-class">我的班级 · {class_ids.join('、')}</div>}
    </section>

    <section className="summary" aria-label="个人学习进度">
      <div className="surface continue-panel">
        <span className="tile-icon"><ThunderboltOutlined /></span>
        <div><h2>继续学习</h2>
          {resume ? <><p>{resume.course_title}</p>
            <Link to={continueTo}>
              {resume.lesson_title}{resume.page ? ' · 第 ' + resume.page + ' 页' : ''} <RightOutlined />
            </Link></> : <p>当前没有进行中的课次。</p>}
        </div>
      </div>
      <div className="surface metrics">
        <div><strong>{courses.length}</strong><span>我的课程</span></div>
        <div><strong>{progress.claimed}</strong><span>进行中</span></div>
        <div><strong>{progress.submitted}<small> / {progress.total}</small></strong><span>课次任务已提交</span></div>
      </div>
    </section>

    <section className="section" aria-labelledby="my-courses">
      <div className="section-head"><h2 id="my-courses"><ReadOutlined /> 我的课程</h2>
        <Link to="/learn/courses">查看全部 <ArrowRightOutlined /></Link>
      </div>
      <CourseCards courses={courses} />
    </section>
    <Link className="surface booking-link" to="/learn/bookings">
      <span className="tile-icon"><CalendarOutlined /></span><span><strong>设备预约入口</strong>
        <small>查询设备情况和预约进度</small></span><ArrowRightOutlined className="booking-arrow" />
    </Link>
  </>;
}
