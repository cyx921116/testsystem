/** 单调请求序号门禁：每次发起或主动失效时递增，只有最新票据允许写回状态。 */
export class LatestRequestGate {
  private ticket = 0;
  private closed = false;

  next(): number {
    if (this.closed) return this.ticket;
    this.ticket += 1;
    return this.ticket;
  }

  invalidate(): number {
    this.ticket += 1;
    return this.ticket;
  }

  isCurrent(ticket: number): boolean {
    return !this.closed && ticket === this.ticket;
  }

  close(): void {
    this.closed = true;
    this.ticket += 1;
  }
}
