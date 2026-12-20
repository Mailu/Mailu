from mailu import models, utils
from mailu.ui import ui, forms, access

import flask
import wtforms_components


@ui.route('/alternative/list/<domain_name>', methods=['GET'])
@access.global_admin
def alternative_list(domain_name):
    domain = models.db.session.get(models.Domain, domain_name) or flask.abort(404)
    return flask.render_template('alternative/list.html', domain=domain)


@ui.route('/alternative/create/<domain_name>', methods=['GET', 'POST'])
@access.global_admin
def alternative_create(domain_name):
    domain = models.db.session.get(models.Domain, domain_name) or flask.abort(404)
    form = forms.AlternativeForm()
    if form.validate_on_submit():
        try:
            form.name.data = utils.normalize_domain_name(form.name.data)
        except ValueError:
            flask.flash('Alternative domain %s is invalid' % form.name.data, 'error')
            return flask.render_template('alternative/create.html',
                domain=domain, form=form)
        if models.domain_name_in_use(form.name.data):
            flask.flash('Domain %s is already used' % form.name.data, 'error')
        else:
            alternative = models.Alternative(domain=domain)
            form.populate_obj(alternative)
            models.db.session.add(alternative)
            models.db.session.commit()
            flask.flash('Alternative domain %s created' % alternative)
            return flask.redirect(
                flask.url_for('.alternative_list', domain_name=domain.name))
    return flask.render_template('alternative/create.html',
        domain=domain, form=form)


@ui.route('/alternative/delete/<alternative>', methods=['GET', 'POST'])
@access.global_admin
@access.confirmation_required("delete {alternative}")
def alternative_delete(alternative):
    alternative = models.db.session.get(models.Alternative, alternative) or flask.abort(404)
    domain = alternative.domain
    models.db.session.delete(alternative)
    models.db.session.commit()
    flask.flash('Alternative %s deleted' % alternative)
    return flask.redirect(
        flask.url_for('.alternative_list', domain_name=domain.name))
