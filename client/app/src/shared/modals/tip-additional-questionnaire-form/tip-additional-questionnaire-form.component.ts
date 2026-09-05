import {ChangeDetectorRef, Component, OnInit, inject, viewChild, viewChildren} from "@angular/core";
import {RenderSchedulerService} from "@app/shared/services/render-scheduler.service";
import {WbTipResolver} from "@app/shared/resolvers/wb-tip-resolver.service";
import {NgbActiveModal} from "@ng-bootstrap/ng-bootstrap";
import {NgForm, FormsModule} from "@angular/forms";
import {WbtipService} from "@app/services/helper/wbtip.service";
import {FieldUtilitiesService} from "@app/shared/services/field-utilities.service";
import {UtilsService} from "@app/shared/services/utils.service";
import {HttpService} from "@app/shared/services/http.service";
import {Answers, Questionnaire} from "@app/models/receiver/receiver-tip-data";
import {WhistleblowerSubmissionService} from "@app/pages/whistleblower/whistleblower-submission.service";
import {NgFormChangeDirective} from "../../directive/ng-form-change.directive";
import {FormComponent} from "@app/pages/whistleblower/form/form.component";
import {RFilesUploadStatusComponent} from "../../partials/rfiles-upload-status/r-files-upload-status.component";
import {TranslatePipe} from "@ngx-translate/core";
import {OrderByPipe} from "@app/shared/pipes/order-by.pipe";

@Component({
    selector: "src-tip-additional-questionnaire-form",
    templateUrl: "./tip-additional-questionnaire-form.component.html",
    standalone: true,
    imports: [FormsModule, NgFormChangeDirective, FormComponent, RFilesUploadStatusComponent, TranslatePipe, OrderByPipe]
})
export class TipAdditionalQuestionnaireFormComponent implements OnInit {
  private readonly renderScheduler = inject(RenderSchedulerService);
  private readonly cdr = inject(ChangeDetectorRef);
  protected whistleblowerSubmissionService = inject(WhistleblowerSubmissionService);
  private readonly wbTipResolver = inject(WbTipResolver);
  private readonly httpService = inject(HttpService);
  private readonly fieldUtilitiesService = inject(FieldUtilitiesService);
  private readonly utilsService = inject(UtilsService);
  protected wbTipService = inject(WbtipService);
  protected activeModal = inject(NgbActiveModal);

  public readonly submissionForm = viewChild<NgForm>("submissionForm");
  readonly stepForms = viewChildren<NgForm>("stepForm");

  _navigation = 0;
  validate: boolean[] = [];
  score = 0;
  questionnaire: Questionnaire;
  answers: Answers = {};
  done = false;
  uploads: Record<string, any>;
  file_upload_url = "api/whistleblower/wbtip/wbfiles";
  hasPreviousStepValue: boolean;
  hasNextStepValue: boolean;

  ngOnInit(): void {
    this.prepareSubmission();
  }

  private updateStatusVariables(): void {
    this.hasPreviousStepValue = this.hasPreviousStep();
    this.hasNextStepValue = this.hasNextStep();
  }

  get navigation(): any {
    return this._navigation;
  }

  set navigation(value: any) {
    if (this._navigation !== value) {
      this._navigation = value;
      this.handleNavigationChange();
    }
  }

  private handleNavigationChange(): void {
    this.updateStatusVariables();
  }

  goToStep(step: number) {
    this.navigation = step;
    this.utilsService.scrollToTop();
  }

  firstStepIndex() {
    return 0;
  };

  lastStepIndex() {
    let last_enabled = 0;

    this.questionnaire.steps.forEach((step, i) => {

      if (step.enabled) {
        last_enabled = i;

      }

    });

    return last_enabled;
  };

  uploading() {
    return this.done && this.utilsService.isUploading(this.uploads);
  }

  calculateEstimatedTime() {
    let timeRemaining = 0;
    if (this.uploads && this.done) {
      for (const key in this.uploads) {
        if (this.uploads[key] && this.uploads[key].flowJs) {
          timeRemaining += this.uploads[key].flowJs.timeRemaining();
        }
      }
    }

    return timeRemaining;
  }

  calculateProgress() {
    let progress = 0;
    if (this.uploads && this.done) {
      for (const key in this.uploads) {
        if (this.uploads[key] && this.uploads[key].flowJs) {
          progress += this.uploads[key].flowJs.progress();
        }
      }
    }

    return progress;
  }

  hasNextStep() {
    return this.navigation < this.lastStepIndex();
  };

  hasPreviousStep() {
    return this.navigation > this.firstStepIndex();
  };

  runValidation() {
    this.validate[this.navigation] = true;

    if (!this.whistleblowerSubmissionService.checkForInvalidFields(this)) {
      this.utilsService.scrollToTop();
      return false;
    }

    return true;
  };

  areReceiversSelected() {
    return true;
  };

  prepareSubmission() {
    this.done = false;
    this.answers = {};
    this.uploads = {};
    this.questionnaire = this.wbTipService.tip.additional_questionnaire;
    this.fieldUtilitiesService.onAnswersUpdate(this);
  };

  completeSubmission() {
    this.fieldUtilitiesService.onAnswersUpdate(this);

    if (!this.runValidation()) {
      this.utilsService.scrollToTop();
      return;
    }

    this.done = true;
    this.utilsService.resumeFileUploads(this.uploads);

    const intervalId = setInterval(() => {
      this.fieldUtilitiesService.onAnswersUpdate(this);
      // Upload progress is polled outside change detection: render it, also
      // in the modal, a view of its own that the scheduler does not mark
      this.cdr.markForCheck();
      this.renderScheduler.schedule();

      if (this.uploading()) {
        return;
      }

      // A file whose upload failed would be missing from the answers: give the form
      // back to the user, that can upload the file again or remove it and then submit.
      if (this.utilsService.hasFailedUploads(this.uploads)) {
        clearInterval(intervalId);
        this.done = false;
        this.cdr.markForCheck();
        return;
      }

      clearInterval(intervalId);

      this.httpService.whistleBlowerTipUpdate({
        "cmd": "additional_questionnaire",
        "answers": this.answers
      }).subscribe({
          next: () => {
            // The modal is closed only once the answers are saved: closed
            // before, they were lost when the request failed
            this.activeModal.dismiss();
            this.wbTipResolver.reload(() => {
              this.utilsService.reloadCurrentRoute();
            });
          },
          error: () => {
            this.done = false;
            this.cdr.markForCheck();
          }
        }
      );
    }, 1000);
  }

  stepForm(index: number): any {
    const stepForms = this.stepForms();
    if (stepForms && index !== -1) {
      return stepForms.at(index);
    }
  };

  displayStepErrors(index: number): any {
    if (index !== -1) {
      const response = this.stepForm(index);
      if (response) {
        return response?.invalid;
      } else {
        return false;
      }
    }
  };

  displayErrors() {
    this.updateStatusVariables();

    if (!(this.validate[this.navigation])) {
      return false;
    }

    return !!this.displayStepErrors(this.navigation);
  };

  onFormChange() {
    this.fieldUtilitiesService.onAnswersUpdate(this);
  }

  onFileUpload(upload: any) {
    if (upload) {
      this.uploads = upload;
      this.fieldUtilitiesService.onAnswersUpdate(this);
    }
  }
}
