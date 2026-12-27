/** Spinner shown while a page's code is being downloaded. */
export default function PageLoading() {
  return (
    <div className="page page-loading" role="status" aria-label="Loading page">
      <div className="spinner" />
    </div>
  )
}
