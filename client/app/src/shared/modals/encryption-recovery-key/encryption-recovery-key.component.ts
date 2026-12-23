import {ChangeDetectorRef, Component, inject} from "@angular/core";
import {NgbActiveModal, NgbModal, NgbTooltipModule} from "@ng-bootstrap/ng-bootstrap";
import {firstValueFrom} from "rxjs";
import {UtilsService} from "@app/shared/services/utils.service";
import {HttpService} from "@app/shared/services/http.service";
import {ConfirmationWithPasswordComponent} from "@app/shared/modals/confirmation-with-password/confirmation-with-password.component";
import {TranslatePipe} from "@ngx-translate/core";

@Component({
    selector: "src-encryption-recovery-key",
    templateUrl: "./encryption-recovery-key.component.html",
    standalone: true,
    imports: [NgbTooltipModule, TranslatePipe]
})
export class EncryptionRecoveryKeyComponent {
  private readonly activeModal = inject(NgbActiveModal);
  private readonly modalService = inject(NgbModal);
  private readonly httpService = inject(HttpService);
  private readonly cdr = inject(ChangeDetectorRef);
  protected utilsService = inject(UtilsService);

  erk: string;

  protected visible = false;

  // Replace the recovery key with a new one, confirmed with the password
  // also by the users having the two factor authentication enabled
  change() {
    const modalRef = this.modalService.open(ConfirmationWithPasswordComponent, {backdrop: 'static', keyboard: false, ariaLabelledBy: 'modal-title'});
    modalRef.componentInstance.message = "After the change the current key will be invalidated and a new key will be generated.";
    modalRef.componentInstance.confirmFunction = async (secret: string) => {
      const key = await firstValueFrom(this.httpService.requestRecoveryKeyChange(this.utilsService.encodeString(secret)));
      this.erk = key.match(/.{1,4}/g)!.join("-");
      this.cdr.markForCheck();
    };
  }

  dismiss() {
    this.activeModal.dismiss();
  }
}
