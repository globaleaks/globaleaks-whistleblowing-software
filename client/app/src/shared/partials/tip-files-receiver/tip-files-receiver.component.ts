import {CollapsiblePanelComponent} from "@app/shared/components/collapsible-panel/collapsible-panel.component";
import {Component, inject, input} from "@angular/core";
import {UtilsService} from "@app/shared/services/utils.service";
import {AppDataService} from "@app/app-data.service";
import {AuthenticationService} from "@app/services/helper/authentication.service";
import {HttpService} from "@app/shared/services/http.service";
import {NgbModal} from "@ng-bootstrap/ng-bootstrap";
import {ReceiverTipService} from "@app/services/helper/receiver-tip.service";
import {WbFile} from "@app/models/app/shared-public-model";
import {PreferenceResolver} from "@app/shared/resolvers/preference.resolver";
import {MaskService} from "@app/shared/services/mask.service";
import {RedactionData} from "@app/models/component-model/redaction";
import {DatePipe} from "@angular/common";
import {TranslatePipe} from "@ngx-translate/core";
import {ByteFmtPipe} from "@app/shared/pipes/byte-fmt.pipe";
import {OrderByPipe} from "@app/shared/pipes/order-by.pipe";
import {NgbTooltipModule} from "@ng-bootstrap/ng-bootstrap";


@Component({
    selector: "src-tip-files-receiver",
    templateUrl: "./tip-files-receiver.component.html",
    standalone: true,
    imports: [CollapsiblePanelComponent, DatePipe, TranslatePipe, ByteFmtPipe, OrderByPipe, NgbTooltipModule]
})
export class TipFilesReceiverComponent {
  protected maskService = inject(MaskService);
  protected preferenceResolver = inject(PreferenceResolver);
  protected modalService = inject(NgbModal);
  protected httpService = inject(HttpService);
  protected authenticationService = inject(AuthenticationService);
  protected utilsService = inject(UtilsService);
  protected tipService = inject(ReceiverTipService);
  protected appDataService = inject(AppDataService);

  readonly fileUploadUrl = input<string>();
  readonly redactMode = input(false);

  collapsed = false;

  getSortedWBFiles(data: WbFile[]): WbFile[] {
    return data;
  }

  isWbFileRead(file: WbFile): boolean {
    return new Date(this.tipService.tip.last_access) > new Date(file.creation_date);
  }

  displayName(file: WbFile): string {
    // Privileged recipients receive the real name from the server; cover it
    // with the same placeholder used elsewhere while outside the masking editor.
    if (this.maskService.isMasked(file.ifile_id, this.tipService.tip) && !this.redactMode() &&
        (this.preferenceResolver.dataModel?.profile?.permissions?.can_mask_information ||
         this.preferenceResolver.dataModel?.profile?.permissions?.can_redact_information)) {
      return String.fromCharCode(0x2591).repeat(file.name.length);
    }

    return file.name;
  }

  canAccessFile(file: WbFile): boolean {
    // The content is reachable when the file is not masked, or when a
    // privileged recipient views it inside the masking editor (redact mode).
    return !this.maskService.isMasked(file.ifile_id, this.tipService.tip) ||
      (this.redactMode() &&
        (this.preferenceResolver.dataModel?.profile?.permissions?.can_mask_information ||
         this.preferenceResolver.dataModel?.profile?.permissions?.can_redact_information));
  }

  redactFileOperation(operation: string, content_type: string, file: any, tip_id: string) {
    const redactionData:RedactionData= {
      reference_id: file.ifile_id,
      internaltip_id: this.tipService.tip.id,
      entry: "0",
      operation: operation,
      content_type: content_type,
      temporary_redaction: [],
      permanent_redaction: [],
    };

    if (operation === 'full-mask') {
      redactionData.temporary_redaction = [{ start: '-inf', end: 'inf' }];
    }

    const redaction = this.maskService.getRedaction(file.ifile_id, '0', this.tipService.tip);

    if (redaction) {
      redactionData.id = redaction.id;
      this.tipService.updateRedaction(redactionData, tip_id).subscribe();
    } else {
      this.tipService.newRedaction(redactionData, tip_id).subscribe();
    }
  }
}

