import {Injectable, inject} from "@angular/core";
import {HttpService} from "@app/shared/services/http.service";
import {AppDataService} from "@app/app-data.service";
import {RecieverTipData} from "@app/models/receiver/receiver-tip-data";
import {UtilsService} from "@app/shared/services/utils.service";
import {RedactionData} from "@app/models/component-model/redaction";
import {tap} from 'rxjs/operators';
import {Observable} from 'rxjs';

@Injectable({
  providedIn: "root"
})
export class ReceiverTipService {
  private readonly httpService = inject(HttpService);
  private readonly appDataService = inject(AppDataService);
  protected utils = inject(UtilsService);

  tip: RecieverTipData = new RecieverTipData();

  reset() {
    this.tip = new RecieverTipData();
  }

  initialize(response: RecieverTipData) {
    this.tip = response;

    this.tip.context =
      this.appDataService.contexts_by_id?.[this.tip.context_id];

    this.tip.questionnaire =
      this.appDataService.questionnaires_by_id?.[
        this.tip.context?.questionnaire_id
      ];

    this.tip.msg_receiver_selected = null;
    this.tip.msg_receivers_selector = this.getMsgReceiversSelector();
    this.tip.receivers_by_id = {};
    for (const r of this.tip.receivers) {
      this.tip.receivers_by_id[r.id] = { name: r.name, active: r.active, last_access: r.last_access };
    }
  }


  operation(url: string, operation: string, args: { key: string, value: boolean }) {
    return this.httpService.runOperation(url, operation, args, false).subscribe({});
  }

  newComment(content: string, visibility: string) {
    const param = JSON.stringify({"id": this.tip.msg_receiver_selected, "content": content, "visibility": visibility});
    return this.httpService.rTipsRequestNewComment(param, this.tip.id);
  }

  // The redactions are returned to subscribe to, not subscribed here: the
  // modal of the redaction is closed only once they are saved
  newRedaction(content: RedactionData, tip_id?: string) {
    return this.refreshAfterRedaction(this.httpService.requestCreateRedaction(content), tip_id);
  }

  updateRedaction(content: RedactionData, tip_id?: string) {
    return this.refreshAfterRedaction(this.httpService.requestUpdateRedaction(content), tip_id);
  }

  // The report is read again once the redaction is saved, out of what is
  // returned: a failed reading would leave the modal open on a redaction
  // already saved, and saving it again would send it twice
  private refreshAfterRedaction(request: Observable<RedactionData>, tip_id?: string) {
    return request.pipe(
      tap(() => {
        if (tip_id) {
          this.httpService.receiverTip(tip_id).subscribe((res: any) => {
            this.tip = {...this.tip, wbfiles: [...res.wbfiles], rfiles: [...res.rfiles], redactions: [...res.redactions]};
          });
        } else {
          this.utils.reloadComponent();
        }
      })
    );
  }

  private getMsgReceiversSelector() {
    const msgReceiversSelector = [];

    for (const receiver of this.tip.receivers) {
      if (this.appDataService.receivers_by_id[receiver.id]) {
        const r = this.appDataService.receivers_by_id[receiver.id];
        msgReceiversSelector.push({
          key: r.id,
          value: r.name
        });
      }
    }

    return msgReceiversSelector;
  }
}
