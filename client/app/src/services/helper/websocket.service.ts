import {Injectable, inject} from "@angular/core";
import {Subject} from "rxjs";
import {AuthenticationService} from "@app/services/helper/authentication.service";
import {CryptoService} from "@app/shared/services/crypto.service";
import {RenderSchedulerService} from "@app/shared/services/render-scheduler.service";

export interface PushEvent {
  type: string;
  id: string;
}

@Injectable({
  providedIn: "root"
})
export class WebsocketService {
  private readonly authenticationService = inject(AuthenticationService);
  private readonly cryptoService = inject(CryptoService);
  private readonly renderScheduler = inject(RenderSchedulerService);

  readonly events = new Subject<PushEvent>();

  private socket: WebSocket | null = null;
  private retries = 0;

  connect(): void {
    const session = this.authenticationService.session;

    if (this.socket || !session) {
      return;
    }

    const base = window.location.pathname.match(/^\/t\/[^/]+/)?.[0] ?? "";
    const scheme = window.location.protocol === "https:" ? "wss" : "ws";
    const socket = this.socket = new WebSocket(`${scheme}://${window.location.host}${base}/ws`);

    socket.onopen = async () => {
      const proof = await this.cryptoService.generateDpopProof("GET", "/ws", session.id);
      socket.send(JSON.stringify({session: session.id, proof}));
    };

    socket.onmessage = (message) => {
      this.retries = 0;
      this.events.next(JSON.parse(message.data));
      this.renderScheduler.schedule();
    };

    socket.onclose = () => {
      this.socket = null;
      if (this.authenticationService.session) {
        setTimeout(() => this.connect(), Math.min(30, 2 ** this.retries++) * 1000);
      }
    };
  }
}
